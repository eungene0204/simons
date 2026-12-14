#!/bin/bash
# 무인 실행(뉴스 12시·속설 13시) 공통 준비 — 문제가 있으면 건너뛰지 않고 해결한다(2026-12-14 사용자 지시).
# 흔한 것(코드 뒤처짐 ff·서버 꺼짐)은 여기서 풀고, 못 푼 것은 problems에 담아 claude에 넘긴다(news-strategy-test SKILL.md '문제가 생기면').
# 사용: source prepare.sh  (작업 잠금을 쥔 뒤)
PREPARE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
bash "$PREPARE_DIR/check_backend_fresh.sh" || true   # 서버를 켜기 전에 코드를 먼저 따라잡는다
problems=""
srv_msg="$(bash "$PREPARE_DIR/ensure_servers.sh" 2>&1)"; srv_rc=$?
[ -n "$srv_msg" ] && echo "$srv_msg"
[ $srv_rc = 0 ] || problems="$srv_msg"
fresh_msg="$(bash "$PREPARE_DIR/check_backend_fresh.sh" 2>&1)" || problems="$problems
$fresh_msg"
[ -n "$fresh_msg" ] && echo "$fresh_msg"
problem_note=""
[ -n "$problems" ] && problem_note="시작 전 점검에서 문제가 나왔다. news-strategy-test 스킬 '문제가 생기면' 절대로 먼저 해결한 뒤 진행해: $problems"
