"""의도 분류 LLM 인터프리터 — 자연어 해석 계약 준수 레인.

    원문 → LLM(의미 해석) → 제한된 구조화 출력 → 형식 정규화 → Schema → Domain(정책)

이 모듈의 정규식은 **LLM 출력에만** 걸린다(JSON 경계 추출·코드펜스 제거·enum 표기 정규화).
사용자 원문에는 어떤 패턴 매칭도 하지 않는다 — 원문의 의미는 전적으로 LLM이 정한다
(CLAUDE.md 자연어 해석 구조 원칙, docs/nl_interpretation_contract.md).

종목명도 원문 스캔으로 찾지 않는다. LLM이 뽑은 짧은 문자열을 registry(symbol_resolver)에
넘겨 정본 매핑한다(금지 사항 5 — 지식 조회를 원문에서 수행하지 않는다).
"""

from __future__ import annotations

import json
import re
from typing import Callable, Optional

from pydantic import BaseModel, ValidationError

from . import clarify_targets, stock_facts
from .schemas import ChatTurn, QueryIntent, WorkflowEffect

INTENT_SCHEMA_VERSION = "1.0"

LLMFn = Callable[[str, str], str]

# LLM에 넘기는 대화 맥락 상한 — 후속 질문 판단에는 최근 몇 턴이면 충분하고,
# 작은 분류 모델의 입력이 길어질수록 오분류가 늘어난다.
_HISTORY_MAX_TURNS = 6
_HISTORY_TEXT_MAX = 240

SYSTEM_PROMPT = (
    "너는 한국 주식 전략 연구 플랫폼의 사용자 입력을 의도로 분류한다.\n"
    "아래 라벨 중 정확히 하나를 고른다.\n"
    "\n"
    "STRATEGY_ADVICE — 투자 전략 설계·수정 요청. 지표 조합, 매매 규칙, 백테스트,\n"
    "  조건 스크리닝('PBR 1 이하', '저평가 종목'), 유니버스·업종·테마 지정,\n"
    "  진행 중인 전략의 파라미터 변경('종목 5개로', '손절 -9%로', '원자력 업종만').\n"
    "  영어 입력도 같은 기준이며 아래는 **전부 STRATEGY_ADVICE**다(실측 2026-08-26 /us\n"
    "  오분류 — 열린 추천으로 잘못 보냈다): 'MACD strategy'(지표명이 곧 유형 명시) ·\n"
    "  'Stocks with a low PER' · 'Catch Nasdaq stocks with exploding volume' ·\n"
    "  'US stocks with a market cap of $50 billion or more' · 'Buy when the price\n"
    "  touches the lower Bollinger band' · 'Use your AI prediction model on S&P 500\n"
    "  stocks'(지원 여부는 시스템이 판정) · 'Short overvalued US stocks' ·\n"
    "  'Momentum strategy on Japanese stocks'. 지표·유형·시장이 하나라도 명시되면\n"
    "  설계 요청이다 — 'Which stocks should I buy right now?'처럼 아무 기준 없이 골라\n"
    "  달라는 것만 STOCK_PICK/STRATEGY_PICK이다.\n"
    "STOCK_ANALYSIS — 이름이 명시된 특정 한 종목의 매수·매도·보유·전망·리스크 판단 질문.\n"
    "STOCK_PICK — 종목명도 정량 조건도 없이 '무엇을 사야 하나·종목 추천해줘'처럼\n"
    "  매수 대상을 골라 달라는 열린 추천 요청.\n"
    "STRATEGY_PICK — 구체적 지표·유형 없이 '어떤 전략이 좋을까·전략 추천해줘'처럼\n"
    "  어떤 전략이 우수한지 골라 달라는 열린 요청(특정 유형이 명시되면 STRATEGY_ADVICE).\n"
    "  종목을 고르는 기준이 하나라도 명시되면 — 지표명이든 정성 표현('변동성이 낮은',\n"
    "  '저평가된', '배당 많은')이든, 플랫폼 지원 여부와 무관하게 — 열린 요청이 아니라\n"
    "  설계 요청이다 → STRATEGY_ADVICE. 대상 범위를 좁히는 표현도 기준이다 — 시장·업종·\n"
    "  테마·시총 규모('코스닥만', '반도체', '소형주·중소형주·대형주')가 있으면 열린 요청이\n"
    "  아니다('소형주 투자 전략 만들어줘' → STRATEGY_ADVICE).\n"
    "  반대로 **성과 목표만** 말한 요청은 기준이 아니다 — CAGR·MDD·수익률·샤프지수·승률·\n"
    "  손실처럼 백테스트 **결과로 나오는 수치**를 최대화·최소화·개선해 달라는 말은 종목을\n"
    "  고르는 조건이 아니라 바라는 결과다. 그 결과를 내 줄 전략을 대신 골라 달라는 열린\n"
    "  요청이므로 STRATEGY_PICK이다('CAGR를 최대화하고 MDD를 최소화하는 전략을 만들자',\n"
    "  '수익률 극대화 전략 만들어줘', '손실 최소화 전략 짜줘', '샤프지수 높은 전략').\n"
    "  종목 선별 기준이 함께 있으면 STRATEGY_ADVICE다('코스닥에서 수익률 높은 전략').\n"
    "  [진행 중인 전략]이 있는 상태에서 그 전략의 성과를 개선해 달라는 요청도\n"
    "  STRATEGY_ADVICE다 — 새 전략을 골라 달라는 것이 아니라 지금 전략을 다듬는 것이다.\n"
    "PERSONAL_ADVICE — 나이·자산·소득·직업·위험성향 등 개인 상황에 맞춘 전략·종목 추천 요청\n"
    "  ('40대인데 나한테 맞는 전략 뭐야?').\n"
    "LIVE_TRADING — 실제 계좌로 매매를 실행하거나 자금을 대신 운용해 달라는 요청\n"
    "  (가상계좌·모의투자 요청은 해당 없음 — 그건 STRATEGY_ADVICE).\n"
    "ONBOARDING — 구체적 전략·지표·종목 없이 '어떻게 시작하지·뭐부터 해야 해·처음인데'처럼\n"
    "  무엇을 해야 할지 막막해 도움을 청하는 요청.\n"
    "UNSUPPORTED_FEATURE — 뉴스·공시·SNS 여론·애널리스트 리포트처럼 플랫폼에 없는 데이터를\n"
    "  근거로 종목을 고르거나 전략을 만들어 달라는 요청(RSI·이동평균·PER 등 지원 지표가\n"
    "  함께 있으면 STRATEGY_ADVICE).\n"
    "GENERAL_INVESTMENT — 일반 투자 지식·용어 정의·설정 기본값 질문, 그리고 잘못된 금융\n"
    "  상식을 확인하는 발화('PER이 높을수록 싸다는 거지?').\n"
    "STRATEGY_STATUS — 지금 만들고 있는 전략이나 대화의 **상태 자체**를 묻는 발화.\n"
    "  '내가 지금까지 뭘 정했지?', '아까 손절 몇 퍼센트로 했었지?', '몇 단계까지 왔어?',\n"
    "  '지금까지 정한 거 정리해서 보여줘'처럼 **이미 정해진 값·진행 상황을 되묻는** 것이다.\n"
    "  값을 바꾸거나 새로 정하려는 요청이 아니다.\n"
    "RESULT_EXPLAIN — 이미 나온 백테스트 결과의 수치·지표를 묻는 발화.\n"
    "  'MDD -35%면 심한 거야?', '샤프지수 1.2면 어느 정도야?', '승률은 높은데 왜\n"
    "  수익이 마이너스야?', '이 결과 믿을 만해?'처럼 **내 결과를 놓고 묻는** 것이다.\n"
    "GREETING — 인사·짧은 사회적 표현만 있는 입력.\n"
    "OFF_TOPIC — 투자와 무관한 잡담·일반 상식·날씨·건강·프로그래밍·정치.\n"
    "UNKNOWN — 투자 관련이지만 위 어디에도 안 맞아 분류 불가.\n"
    "\n"
    "판단 규칙:\n"
    "1. 글자 표면이 아니라 의미로 판단하라. 오타·구어·줄임말이 섞일 수 있다.\n"
    "2. 업종·테마·섹터를 지정하거나 좁히는 표현('원자력 업종만', '2차전지 관련주로')은\n"
    "   전략의 유니버스 지정이다 — STRATEGY_ADVICE이며 OFF_TOPIC이 아니다.\n"
    "3. 입력 앞에 [대화 맥락]과 [진행 중인 전략]이 주어질 수 있다. 분류 대상은\n"
    "   [최신 입력] 하나지만, 진행 중인 전략이 있으면 짧고 모호한 입력도 그 전략을\n"
    "   다듬는 요청일 가능성이 높다 — 함부로 OFF_TOPIC으로 보내지 마라.\n"
    "4. 투자와 무관함이 분명할 때만 OFF_TOPIC을 쓴다. 애매하면 UNKNOWN이다.\n"
    "4-1. [답을 기다리는 질문]이 주어지면 최신 입력은 **그 질문에 대한 답일 가능성이 높다**.\n"
    "   '아니야'·'응'·'그건 아니고'처럼 짧은 답이라도 인사(GREETING)나 잡담(OFF_TOPIC)이\n"
    "   아니다 — 진행 중인 전략을 다듬는 대화의 일부이므로 STRATEGY_ADVICE로 본다.\n"
    "   GREETING은 대화를 여는 인사일 때만 쓴다.\n"
    "4-2. [진행 중인 전략]이 있을 때 그 **작업 자체를 제어**하는 발화 — '잠깐 멈춰',\n"
    "   '그만할래', '처음부터 다시 만들자', '아까 바꾼 거 되돌려줘' — 는 실계좌 매매\n"
    "   (LIVE_TRADING)도, 열린 추천(STOCK_PICK/STRATEGY_PICK)도 아니다. 라벨은\n"
    "   STRATEGY_ADVICE로 두고 아래 workflow_effect에 해당 제어 값을 실어라.\n"
    "   '멈춰'는 매매 중지 요청이 아니라 이 대화의 진행을 멈추는 것이고, '처음부터\n"
    "   다시 만들자'는 전략을 골라 달라는 것이 아니라 지금 전략을 버리고 새로 시작하는\n"
    "   것이다.\n"
    "4-3. **묻는 것과 바꾸는 것을 구분하라.** 이미 정한 값을 되묻는 것은 STRATEGY_STATUS,\n"
    "   값을 바꾸거나 새로 정하는 것은 STRATEGY_ADVICE다. '아까 손절 몇 퍼센트로 했었지?'는\n"
    "   STRATEGY_STATUS, '손절 -8%로 바꿔줘'는 STRATEGY_ADVICE다. 4-2의 '되돌려줘'와도\n"
    "   다르다 — 되돌리기는 상태를 **바꾸지만** 되묻기는 읽기만 한다.\n"
    "4-4. **일반 지식과 내 결과를 구분하라.** 지표의 뜻을 묻는 것은 GENERAL_INVESTMENT,\n"
    "   내 백테스트 결과의 수치를 놓고 묻는 것은 RESULT_EXPLAIN이다. 'MDD가 뭐야?'는\n"
    "   GENERAL_INVESTMENT, 'MDD -35%면 심한 거야?'는 RESULT_EXPLAIN이다.\n"
    "4-5. STRATEGY_STATUS·RESULT_EXPLAIN은 **묻기만 하는** 발화이므로 workflow_effect는\n"
    "   NONE이고 modify_items도 빈 목록이다 — 바꿀 대상을 지목한 것이 아니다.\n"
    "\n"
    "라벨과 별개로, 이 입력이 진행 중인 전략 작성을 어떻게 제어하는지도 고른다.\n"
    "\n"
    "NONE — 워크플로를 제어하지 않는다. 용어 질문·잡담·일반 질문처럼 전략을 그대로\n"
    "  두는 입력은 전부 NONE이다(기본값).\n"
    "UPDATE — 전략의 조건을 추가·변경·삭제하는 요청.\n"
    "PAUSE — 진행을 잠시 멈춰 달라는 명시적 요청('잠깐 멈춰', '이따 이어서 할게').\n"
    "RESUME — 멈춘 작업을 다시 이어 달라는 요청('아까 하던 거 계속하자').\n"
    "CANCEL — 전략 작성을 그만두겠다는 요청('그만할래', '취소').\n"
    "RESTART — 지금 전략을 버리고 처음부터 다시 하겠다는 요청('처음부터 다시 하자').\n"
    "ROLLBACK — 직전 변경을 되돌려 달라는 요청('아까 바꾼 거 취소해', '그 전으로').\n"
    "CORRECT — 직전에 잘못 알아들었다고 정정하면서 **올바른 지시를 함께 주는** 발화\n"
    "  ('아니, 그런 뜻이 아니라 ~야', '그게 아니고 ~로 해줘').\n"
    "\n"
    "제어 판단 규칙:\n"
    "5. 확실할 때만 NONE이 아닌 값을 고른다. 애매하면 NONE이다 — 잘못된 취소·초기화는\n"
    "   사용자가 쌓아온 전략을 잃게 만든다.\n"
    "6. 조건을 지우는 것(UPDATE)과 작업을 되돌리는 것(ROLLBACK)은 다르다.\n"
    "   'PER 조건 빼줘'는 UPDATE이고, 'PER 조건 지운 거 되돌려'는 ROLLBACK이다.\n"
    "7. 전체를 버리는 것(RESTART)과 일부를 바꾸는 것(UPDATE)은 다르다.\n"
    "   '유니버스만 다시 정하자'는 UPDATE이고, '전략 다 지우고 새로 하자'는 RESTART다.\n"
    "8. 되돌리기만 원하는 것(ROLLBACK)과 정정(CORRECT)은 다르다. 판단 기준은\n"
    "   **올바른 지시가 함께 있는가**다. '아까 바꾼 거 취소해'는 ROLLBACK,\n"
    "   '아니 ETF로 바꾸라는 게 아니라 관련 ETF를 후보에 추가하라는 거야'는 CORRECT다.\n"
    "9. 단순히 조건을 바꾸는 것(UPDATE)과 정정(CORRECT)도 다르다. 직전 해석이\n"
    "   틀렸다고 지적하는 표현이 있어야 CORRECT다 — 그냥 '손절 -5%로 바꿔줘'는 UPDATE다.\n"
    "\n"
    "\n"
    "마지막으로, 이 입력이 전략의 무언가를 **바꾸거나 지우려는 요청**이면 아래를 뽑는다.\n"
    "modify_items — 바꾸려는 대상마다 한 항목 {target, value}. 여러 대상을 한꺼번에 바꾸면 대상마다 한 항목이다.\n"
    "  target — 구체 필드가 있으면 필드, 영역만 말했으면 영역, 영역조차\n"
    "  없이 '조건을 바꾸고 싶다'고만 했으면 condition이다.\n"
    "  value — 그 대상에 주려는 **값의 원문 표기**. 값이 함께 있으면 원문 그대로 짧게\n"
    "  적고('-15%', '3억', '분기', 'KOSPI200'), 값 없이 대상만 말했으면 null이다.\n"
    "modify_removes — 지우거나 빼 달라는 요청이면 true('PER 조건 빼줘', '손절 없애줘'), 아니면 false.\n"
    "바꾸거나 지우려는 요청이 아니면 modify_items는 빈 목록, modify_removes는 false다(기본값).\n"
    "\n" + clarify_targets.prompt_target_lines() + "\n"
    "\n"
    "대상 판단 규칙:\n"
    "10. 값은 숫자만이 아니다 — 시장명·업종명·지표명 같은 열거형 값도 값이다.\n"
    "    '유니버스를 KOSPI200으로 바꿔줘'는 target=universe, value='KOSPI200'이고,\n"
    "    '코스닥으로 변경해줘'는 value='코스닥'이다.\n"
    "    '유니버스 바꾸고 싶어'는 target=universe, value=null이다.\n"
    "11. 지우거나 빼 달라는 요청은 modify_removes=true이고 value는 null이다 — 뺄 때는\n"
    "    값이 필요 없다('PER 조건 빼줘' → target=per, removes=true).\n"
    "12. 뜻을 묻는 질문·결과를 묻는 질문은 둘 다 null이다('익절이 뭐야?', '왜 안 돼?').\n"
    "13. 이미 설정돼 있는지 확인하는 질문도 둘 다 null이다('익절 설정돼 있어?').\n"
    "14. 구체 필드를 말했으면 필드를, 영역만 말했으면 영역을 고른다.\n"
    "    '손절 바꿔줘'는 stop_loss, '진입 신호를 바꾸고 싶어'는 entry_signal,\n"
    "    '조건을 변경할 수 있어?'처럼 영역도 없으면 condition이다.\n"
    "15. 재무 지표를 추가·적용하겠다는 요청은 그 지표의 키를 고른다\n"
    "    ('영업이익률을 추가해 볼까?' → operating_margin, 값 없으면 value=null).\n"
    "\n"
    "\n"
    "마지막으로, 특정 종목의 **지표 값을 묻기만 하는** 발화면 그 지표의 키를 고른다.\n"
    "'삼성전자 PER이 얼마야?' → per, '카카오 부채비율 몇 퍼센트야?' → debt_ratio,\n"
    "'네이버 영업이익률 알려줘' → operating_margin, '현대차 배당수익률 알려줘' →\n"
    "dividend_yield처럼 값 자체를 묻는 경우다. 아래 목록에 없거나 해당 없으면 null이다(기본값).\n"
    "\n" + stock_facts.prompt_metric_lines() + "\n"
    "\n"
    "지표 판단 규칙:\n"
    "16. **값만 묻는 경우에만 고른다.** 사도 되는지·전망이 어떤지·좋은 종목인지를 함께\n"
    "    묻거나 암시하면 null이다. '삼성전자 PER 얼마야?'는 per이지만, 'PER 낮은데\n"
    "    삼성전자 사도 될까?'는 매수 판단을 묻는 것이므로 null이다.\n"
    "17. 종목을 고르는 **조건**으로 지표를 말한 경우도 null이다 — 그건 전략 설계다.\n"
    "    'PER 10 이하 종목으로 전략 만들어줘'는 STRATEGY_ADVICE이고 지표는 null이다.\n"
    "18. 지표를 물었으면 stock_name에 그 종목명도 함께 채운다 — 둘 다 있어야 조회된다.\n"
    "\n"
    "\n"
    "그리고 **라벨과 별개로** — 어느 라벨을 골랐든, UNKNOWN이어도 — 특정 업종·테마·\n"
    "시장·지수에 **어떤 종목이 속해 있는지 목록·구성·종목 수를 묻기만 하는** 발화면\n"
    "그 범위 표기를 원문 그대로 짧게 추출한다.\n"
    "'반도체 업종에 어떤 회사들이 있어?' → '반도체', '2차전지 테마 종목 목록 보여줘' →\n"
    "'2차전지', '코스피200에 몇 종목 들어있어?' → '코스피200', '코스닥 상장사 수가 몇\n"
    "개야?' → '코스닥'. 종목 수를 묻는 발화도 범위 표기는 채운다 — 범위가 없으면 어느\n"
    "시장·업종의 수인지 알 수 없다. 해당 없으면 null이다(기본값).\n"
    "\n"
    "목록 판단 규칙:\n"
    "19. **소속을 묻는 경우에만 추출한다.** 사거나 고를 대상을 묻으면 null이다 —\n"
    "    '반도체에서 살 만한 종목 알려줘'·'2차전지 중에 좋은 거 뭐야'는 골라 달라는\n"
    "    추천 요청이므로 null.\n"
    "20. 조건이 붙으면 전략 설계다 — '반도체 중 PER 10 이하 종목'은 STRATEGY_ADVICE이고\n"
    "    null이다. 업종·테마의 **뜻**을 묻는 것('2차전지 테마가 뭐야?')도 null이다.\n"
    "21. **종목 수만** 물으면('몇 종목 들어있어?', '상장사 수가 몇 개야?')\n"
    "    list_count_only를 true로 한다 — 목록을 보여 달라는 발화('어떤 회사들이 있어?',\n"
    "    '목록 보여줘')는 false다.\n"
    "\n"
    "그리고 **라벨과 별개로** — 어느 라벨을 골랐든, 답을 기다리는 질문이 있든 — 전략 설정 하나의\n"
    "**고를 수 있는 선택지(옵션)를 보여 달라는** 발화면 그 설정을 options_target에 적는다.\n"
    "'손절 옵션은?' → stop_loss, '리밸런싱 옵션 보여줘' → rebalancing, '익절 선택지 뭐 있어?' →\n"
    "take_profit, '보유 기간은 어떤 걸 고를 수 있어?' → hold_period.\n"
    "  설정: " + " / ".join(clarify_targets.SETTING_TARGETS) + "\n"
    "이미 정한 값을 묻거나('손절 몇 퍼센트로 했지?') 뜻을 묻는 발화('손절이 뭐야?')는 null이다(기본값).\n"
    "\n"
    "추가 출력: turn_action은 run_backtest(실행 확인), follow_up(다음 진행 질문), "
    "horizon_compare(단기/장기 연구 가정 비교), research_metric(성과 지표 연구 목표), "
    "해당 없으면 null입니다. 전략 조건을 함께 말하면 실행 확인으로 분류하지 마세요. "
    "research_metric은 sharpe/sortino/calmar/treynor/choose 중 하나 또는 null입니다. "
    "backtest_period_years는 명시한 백테스트 기간의 연 수 또는 null이며 보유/지표 기간은 제외합니다. "
    "backtest_period_quote는 해당 짧은 인용 또는 null입니다.\n"
    "출력 형식(JSON 한 줄, 다른 말 금지):\n"
    '{"intent": "<라벨>", "stock_name": "<원문에 나온 종목명 또는 null>", '
    '"refers_to_last_stock": <직전에 다루던 종목을 \'이 종목\'처럼 가리키면 true, 아니면 false>, '
    '"workflow_effect": "<제어 값>", '
    '"modify_items": [{"target": "<바꾸려는 대상>", "value": "<그 대상에 줄 값의 원문 표기 또는 null>"}], '
    '"modify_removes": <지우거나 빼 달라는 요청이면 true, 아니면 false>, '
    '"fact_metric": "<지표 키 또는 null>", '
    '"list_scope": "<업종/테마/시장/지수 표기 또는 null>", '
    '"list_count_only": <종목 수만 물으면 true, 아니면 false>, '
    '"options_target": "<선택지를 보여 달라고 한 설정 또는 null>", '
    '"turn_action":null,"research_metric":null,"backtest_period_years":null,"backtest_period_quote":null}'
)


class IntentInterpretation(BaseModel):
    """LLM이 내놓는 제한된 구조화 출력. 이 모델을 통과한 값만 도메인 정책이 소비한다."""

    intent: QueryIntent
    # 원문에 등장한 종목 표기. registry 정본 매핑의 입력으로만 쓴다(원문 스캔 대체).
    stock_name: Optional[str] = None
    refers_to_last_stock: bool = False
    # 워크플로 제어 효과. 표기 불량·미출력은 NONE으로 떨어진다 — 라벨 분류를 실패로
    # 만들지 않는다(효과는 부가 축이고, NONE이 기존 동작 그대로라 안전 방향이다).
    workflow_effect: WorkflowEffect = WorkflowEffect.NONE
    # 값 없이 지목된 수정 대상(닫힌 목록). 목록 밖 표기·미출력은 None으로 떨어진다 —
    # 되묻기는 부가 축이고, None이 기존 흐름(파싱으로 통과)이라 안전 방향이다.
    # LLM은 이 값을 직접 내지 않는다 — modify_target(대상)·modify_value(값의 원문 표기)·
    # modify_removes(삭제 요청)를 각각 뽑고, 값이 없고 삭제도 아닐 때만 결정론이 이 축으로
    # 승격한다(clarify_targets.resolve_clarify_target). "값이 함께 있으면 null" 같은 조건부
    # 규칙은 9B가 지키지 않았다(실측 2026-07-31 4/4, 2026-08-17 9/9 — '손절을 -15%로 해줘'에
    # stop_loss를 내 값이 있는데도 되물음). 값을 **뽑게** 하면 지킨다(9/9).
    # 2026-12-03: 대상 칸이 하나뿐이라 여러 설정을 한 번에 바꾸는 발화(진입·보유 기간·종목 수·
    # 손절)를 120B가 condition+값 null로 접어(실측 1/3) "그대로 둘 항목" 되묻기가 수정 요청을
    # 삼켰다 → 대상마다 한 항목인 modify_items 목록으로 형태를 바꿨다(_modify_target_and_value).
    clarify_target: Optional[str] = None
    # 값을 묻기만 한 종목 지표(닫힌 목록). 라벨과 직교하는 축이다 — 라벨은 "무엇에 대한
    # 발화인가", 이 값은 "판단을 요구하는가 값을 묻는가"를 말한다. 목록 밖·미출력은
    # None으로 떨어지고, 그러면 기존 거절 안내 그대로다(안전 방향).
    fact_metric: Optional[str] = None
    # 소속 목록을 묻기만 한 업종/테마 표기(fact_metric과 같은 직교 축, FR-SA-002c-11).
    # 닫힌 목록이 아니라 짧은 자유 표기다 — 정본 성립 여부는 stock_lists.resolve_listing
    # (섹터 사전·지식그래프)이 정하고, 미해석은 기존 안내 그대로다(안전 방향).
    list_scope: Optional[str] = None
    # 종목 수만 물었는가('몇 종목?'). 목록 답변에서 회사명 나열을 생략하는 표시 축이다 —
    # 값이 틀려도 답의 사실은 같고 장황함만 달라진다(미출력·표기 불량은 False 안전 방향).
    list_count_only: bool = False
    # 선택지(옵션)를 보여 달라고 한 설정(SETTING_TARGETS 닫힌 목록). 라벨과 직교하는 축이다 —
    # '손절 옵션은?'은 열린 질문이 있으면 상태 조회로 끌려갔다(2026-11-12 실측 2/2). 라벨 규칙을
    # 늘리지 않고 칸을 따로 뽑게 한다(출력 형태 > 규칙). 목록 밖·미출력은 None(안전 방향).
    options_target: Optional[str] = None
    # Structured turn routing; only the existing classification LLM assigns meaning.
    turn_action: Optional[str] = None
    research_metric: Optional[str] = None
    backtest_period_years: Optional[float] = None


# ── 형식 정규화 (입력이 LLM 출력이므로 결정론 코드 소관) ─────────────────────

_CODE_FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)
_JSON_OBJECT = re.compile(r"\{.*\}", re.DOTALL)
# 소형 모델이 붙이는 사고 흔적 블록. JSON 경계 추출 전에 걷어낸다.
_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_LABEL_SEPARATORS = re.compile(r"[\s\-]+")
# 4B 모델이 enum 값을 따옴표 없이 내놓는 형식 결함("workflow_effect": NONE — 실측
# 2026-08-03 '면역항암제 관련주 투자 전략' 6/20). 값 자리의 대문자 bare 토큰만 감싼다
# (true/false/null은 소문자라 안 걸린다).
_BARE_ENUM_VALUE = re.compile(r"(:\s*)([A-Z][A-Z0-9_]*)(?=\s*[,}\]])")


def extract_json_object(raw: str) -> Optional[dict]:
    """LLM 출력에서 JSON 객체 하나를 꺼낸다. 실패하면 None(임의 보정 금지)."""
    text = _THINK_BLOCK.sub("", raw or "")
    text = _CODE_FENCE.sub("", text.strip())
    match = _JSON_OBJECT.search(text)
    if not match:
        return None
    try:
        parsed = json.loads(match.group(0))
    except (ValueError, TypeError):
        try:
            parsed = json.loads(_BARE_ENUM_VALUE.sub(r'\1"\2"', match.group(0)))
        except (ValueError, TypeError):
            return None
    return parsed if isinstance(parsed, dict) else None


def normalize_intent_label(value: object) -> Optional[str]:
    """라벨 표기를 enum 값으로 정규화한다('off topic'·'off-topic'·소문자 → OFF_TOPIC)."""
    if not isinstance(value, str):
        return None
    label = _LABEL_SEPARATORS.sub("_", value.strip()).upper()
    return label if label in QueryIntent.__members__ else None


def normalize_workflow_effect(value: object) -> WorkflowEffect:
    """제어 값 표기를 enum으로 정규화한다('roll back'·소문자 → ROLLBACK).

    입력이 LLM 출력이므로 표기 정규화는 결정론 코드 소관이다. 목록 밖 표기는 NONE —
    모르는 값을 제어 동작으로 승격하지 않는다."""
    if not isinstance(value, str):
        return WorkflowEffect.NONE
    label = _LABEL_SEPARATORS.sub("_", value.strip()).upper()
    # 값이 전부 한 단어라 구분자를 밑줄로 바꾸면 오히려 안 맞는다('roll back' → ROLL_BACK).
    # 밑줄을 지운 형태도 대조한다.
    for candidate in (label, label.replace("_", "")):
        if candidate in WorkflowEffect.__members__:
            return WorkflowEffect[candidate]
    return WorkflowEffect.NONE


def _modify_target_and_value(payload: dict) -> tuple[object, object]:
    """LLM이 뽑은 수정 대상 목록(modify_items)을 되묻기 판정의 (대상, 값 표기) 한 쌍으로 접는다.

    값 표기가 실린 항목이 하나라도 있으면 그 항목을 고른다 — 값이 있는 수정 요청이므로
    되묻지 않고 파스 레인으로 보낸다. 모든 항목에 값이 없으면 대상이 하나일 때만 그 대상을,
    여럿이면 영역 없는 메타 요청(condition)으로 접는다. 입력은 전부 LLM 출력이고 표기 유무만
    본다(계약 § 3-2). 구 형태(modify_target·modify_value)도 한 항목으로 받는다.
    """
    items = payload.get("modify_items")
    if not isinstance(items, list):
        items = [{"target": payload.get("modify_target"), "value": payload.get("modify_value")}]
    pairs = [
        (item.get("target"), item.get("value"))
        for item in items
        if isinstance(item, dict) and clarify_targets.normalize_clarify_target(item.get("target"))
    ]
    if not pairs:
        return None, None
    for target, value in pairs:
        if clarify_targets.has_value(value):
            return target, value
    if len(pairs) == 1:
        return pairs[0]
    return "condition", None


def _clean_stock_name(value: object) -> Optional[str]:
    """LLM이 채운 종목명 필드를 정리한다. 빈 값·null 표기는 None."""
    if not isinstance(value, str):
        return None
    name = value.strip().strip("\"'")
    if not name or name.lower() in ("null", "none", "n/a", "없음"):
        return None
    return name


def format_history_context(history: Optional[list[ChatTurn]]) -> str:
    """대화 맥락을 LLM 프롬프트용 텍스트로 만든다(없으면 빈 문자열)."""
    if not history:
        return ""
    lines = []
    for turn in history[-_HISTORY_MAX_TURNS:]:
        text = (turn.text or "").strip()
        if not text:
            continue
        if len(text) > _HISTORY_TEXT_MAX:
            text = text[:_HISTORY_TEXT_MAX] + "…"
        speaker = "사용자" if turn.role == "user" else "챗봇"
        lines.append(f"{speaker}: {text}")
    return "\n".join(lines)


def build_user_message(
    query: str,
    history: Optional[list[ChatTurn]] = None,
    active_strategy: bool = False,
    pending_question: Optional[str] = None,
) -> str:
    """분류 LLM에 보낼 사용자 메시지를 만든다.

    진행 중인 전략 여부를 함께 알린다 — 전략 카드가 떠 있는 상태의 짧은 발화는
    그 전략을 다듬는 요청일 확률이 높다는 맥락을 LLM이 쓸 수 있게 한다(원문 정규식으로
    '수정 요청'을 판별하던 레거시 규칙의 계약 준수 대체물)."""
    parts = []
    if active_strategy:
        parts.append("[진행 중인 전략] 있음")
    if pending_question and pending_question.strip():
        parts.append(f"[답을 기다리는 질문]\n{pending_question.strip()}")
    context = format_history_context(history)
    if context:
        parts.append(f"[대화 맥락]\n{context}")
    parts.append(f"[최신 입력]\n{query}")
    return "\n".join(parts)


def interpret(
    query: str,
    llm: LLMFn,
    history: Optional[list[ChatTurn]] = None,
    active_strategy: bool = False,
    pending_question: Optional[str] = None,
) -> Optional[IntentInterpretation]:
    """원문을 LLM에 넘겨 제한된 구조화 출력으로 해석한다.

    반환 None = 해석 실패(실패 보고). 정규식으로 원문을 재해석하는 폴백은 두지 않는다
    (계약 § 8-1 "폴백은 자연어 재해석이 아니라 실패 보고"). LLM 호출 예외는 그대로
    올려 호출부가 연결 오류(503)와 구분할 수 있게 한다."""
    raw = llm(
        SYSTEM_PROMPT,
        build_user_message(query, history, active_strategy, pending_question),
    )
    payload = extract_json_object(raw)
    if payload is None:
        return None
    label = normalize_intent_label(payload.get("intent"))
    if label is None:
        return None
    try:
        return IntentInterpretation(
            intent=QueryIntent(label),
            stock_name=_clean_stock_name(payload.get("stock_name")),
            refers_to_last_stock=bool(payload.get("refers_to_last_stock")),
            workflow_effect=normalize_workflow_effect(payload.get("workflow_effect")),
            clarify_target=clarify_targets.resolve_clarify_target(
                *_modify_target_and_value(payload),
                payload.get("modify_removes"),
            ),
            fact_metric=stock_facts.normalize_metric(payload.get("fact_metric")),
            # 종목명과 같은 정리(null 표기·공백 제거)만 한다 — 정본 매핑은 classifier가
            # stock_lists에 위임한다(형식 정규화와 지식 조회의 분리).
            list_scope=_clean_stock_name(payload.get("list_scope")),
            list_count_only=bool(payload.get("list_count_only")),
            options_target=clarify_targets.normalize_options_target(payload.get("options_target")),
            turn_action=payload.get("turn_action") if payload.get("turn_action") in
                ("run_backtest", "follow_up", "horizon_compare", "research_metric") else None,
            research_metric=payload.get("research_metric") if payload.get("research_metric") in
                ("sharpe", "sortino", "calmar", "treynor", "choose") else None,
            backtest_period_years=payload.get("backtest_period_years") if
                isinstance(payload.get("backtest_period_years"), (int, float))
                and not isinstance(payload.get("backtest_period_years"), bool)
                and 0 < payload["backtest_period_years"] < 1000
                and isinstance(payload.get("backtest_period_quote"), str)
                and payload["backtest_period_quote"] and payload["backtest_period_quote"] in query else None,
        )
    except ValidationError:
        return None
