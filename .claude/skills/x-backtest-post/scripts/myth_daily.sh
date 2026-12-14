#!/bin/bash
# 매일 13:00(launchd: ~/Library/LaunchAgents/im.nullstock.myth-daily.plist)에 속설 검증 시리즈를 무인으로 만들고 게시한다.
# 절차: references/myth_unattended.md   로그: ~/Library/Logs/nullstock-myth-daily.log   보고: ~/nullstock-cf/myth-daily-<날짜>.md
set -uo pipefail
export PATH="/Users/eugene/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
REPO="/Users/eugene/nullalgo/simons"
DAY="$(TZ=Asia/Seoul date +%F)"
REPORT="$HOME/nullstock-cf/myth-daily-$DAY.md"
notify() { osascript -e "display notification \"$1\" with title \"널스탁 속설 검증\"" >/dev/null 2>&1 || true; }
source "$REPO/.claude/skills/news-strategy-test/scripts/auto_lock.sh"

echo "=== $(date) 시작 ($DAY)"
acquire_auto_lock myth || acquire_auto_lock myth || { notify "다른 자동 작업이 3시간 넘게 끝나지 않아 건너뛰었어요"; exit 0; }
source "$REPO/.claude/skills/news-strategy-test/scripts/prepare.sh"
cd "$REPO"
# 오늘 속설 게시 요청이 한 번이라도 나갔으면(post_to_x.py가 보내기 전에 남긴다) 다시 올리지 않는다 — 실패처럼 보여도 올라갔을 수 있다.
run_claude() {
  local guard=""
  grep -q "^$DAY attempt .*myth-" "$HOME/nullstock-cf/posted.log" 2>/dev/null &&
    guard="오늘 X 게시 요청이 이미 나갔다($HOME/nullstock-cf/posted.log). 게시 명령(--post)은 실행하지 말고, 올라간 글을 확인해 기록·연구노트·보고서만 마무리해."
  claude -p "/x-backtest-post 속설 검증 무인 실행: 오늘($DAY) 편을 references/myth_unattended.md 절차대로 주제 선정부터 게시까지 진행하고 보고서는 $REPORT 에 남겨. $1 $guard" \
    --permission-mode bypassPermissions --output-format text
}
run_claude "$problem_note"
code=$?
if [ ! -f "$REPORT" ]; then
  echo "[재시도] 보고서가 없다(코드 $code) — 10분 뒤 원인을 해결하고 이어서 진행한다"
  sleep 600
  run_claude "앞선 실행이 보고서 없이 끝났다(코드 $code). 로그 $HOME/Library/Logs/nullstock-myth-daily.log와 $HOME/nullstock-cf의 오늘 작업 폴더를 보고 원인을 해결한 뒤(news-strategy-test 스킬 '문제가 생기면') 이어서 진행해"
  code=$?
fi
if [ -f "$REPORT" ]; then
  notify "$(head -1 "$REPORT" | cut -c1-80)"; open "$REPORT"
else
  notify "실행이 끝났지만 보고서가 없어요(코드 $code) — 로그 확인"
fi
echo "=== $(date) 끝 (코드 $code)"
