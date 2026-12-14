#!/bin/bash
# 무인 실행(뉴스 12시·속설 13시)이 운영과 같은 코드로 해석하는지 확인한다(2026-11-26).
# 뒤처졌을 때의 처리는 2026-12-14부터 '건너뜀'이 아니라 해결 후 진행이다(prepare.sh → news-strategy-test SKILL.md '문제가 생기면').
# 2026-11-25 사고: 8000번 백엔드가 v16.51로 떠 있어 v16.52(시장 지수 등락률, 11-24 배포) 문장이 '해석 단계에서 멈춤'으로 빠졌다 —
# 운영 결함이 아니라 옛 서버를 시험한 결과였다. 서버를 띄우거나 재시작하지 않는다(다른 세션의 요청을 끊는다).
# 사용: bash check_backend_fresh.sh   종료 코드 0=최신, 1=뒤처짐(이유 출력). git fetch 실패는 판정 없이 0(경고만).
REPO="/Users/eugene/nullalgo/simons"
cd "$REPO" || exit 0
if ! git fetch -q origin main 2>/dev/null; then
  echo "[경고] origin/main을 받지 못해 최신 여부를 확인하지 못했다"; exit 0
fi
# ① 원래 checkout이 origin/main보다 뒤처졌으면 fast-forward로 따라잡는다(무인 실행이 이 checkout의 스크립트·노트 파일을 쓴다).
# 2026-12-04~07·12-08~10 사고: 워크트리에서 커밋·푸시한 뒤 원래 checkout을 pull하지 않아 뉴스·속설이 연달아 건너뛰어졌다.
# 자기 커밋이 없고(ahead 0) ff가 되는 경우만 — 미커밋 수정이 들어오는 커밋과 겹쳐 ff가 막히면 예전처럼 멈춘다.
behind=$(git rev-list --count HEAD..origin/main 2>/dev/null || echo 0)
if [ "${behind:-0}" -gt 0 ]; then
  ahead=$(git rev-list --count origin/main..HEAD 2>/dev/null || echo 1)
  if [ "${ahead:-1}" -eq 0 ] && git merge --ff-only -q origin/main 2>/dev/null; then
    echo "[정보] 원래 checkout을 origin/main으로 따라잡았다(커밋 ${behind}개)"
  elif [ "$(git rev-list --count HEAD..origin/main -- backend)" -gt 0 ]; then
    echo "[중단] 원래 checkout이 origin/main보다 backend 커밋 ${behind}개 뒤처졌고 fast-forward가 안 된다(자기 커밋 ${ahead}개 또는 미커밋 수정 충돌)"; exit 1
  fi
fi
# ② 실제로 8000을 띄운 코드(프로세스의 작업 폴더 — 워크트리일 수 있다)가 origin/main의 backend 변경을 받았는가.
# 2026-12-06 발견: 서버는 워크트리(simons-wt/…)에서 뜰 때가 있어, 원래 checkout만 보면 옛 서버를 놓친다.
# --reload 서버는 소켓을 자식 작업 프로세스(multiprocessing spawn)와 나눠 잡으므로 포트 프로세스와 부모를 함께 본다.
pids=$(lsof -tnP -iTCP:8000 -sTCP:LISTEN 2>/dev/null)
[ -n "$pids" ] || exit 0   # 응답 여부는 check_servers.sh 소관
reload=""; srv=""
for p in $pids; do
  for q in "$p" "$(ps -o ppid= -p "$p" | tr -d ' ')"; do
    case "$(ps -o command= -p "$q" 2>/dev/null)" in *--reload*) reload=1 ;; esac
    [ -n "$srv" ] || srv=$(lsof -a -p "$q" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p')
  done
done
if [ -n "$srv" ] && git -C "$srv" rev-parse -q --verify HEAD >/dev/null 2>&1; then
  sbehind=$(git -C "$srv" rev-list --count HEAD..origin/main -- backend 2>/dev/null || echo 0)
  if [ "${sbehind:-0}" -gt 0 ]; then
    echo "[중단] 8000번 백엔드를 띄운 코드($srv, $(git -C "$srv" rev-parse --short HEAD))가 origin/main보다 backend 커밋 ${sbehind}개 뒤처졌다(그 폴더를 따라잡고 백엔드 재시작 필요)"; exit 1
  fi
fi
[ -n "$reload" ] && exit 0   # --reload 서버는 코드가 바뀌면 스스로 다시 읽는다
# ③ --reload가 아닌 서버가 마지막 backend 커밋보다 먼저 떴다(코드는 받았는데 재시작 안 함)
pid=$(echo "$pids" | head -1)
started=$(LC_ALL=C date -j -f "%a %b %d %T %Y" "$(LC_ALL=C ps -o lstart= -p "$pid" | sed 's/  */ /g;s/^ //;s/ $//')" +%s 2>/dev/null) || exit 0
last=$(git -C "${srv:-$REPO}" log -1 --format=%ct HEAD -- backend)
if [ -n "$started" ] && [ -n "$last" ] && [ "$started" -lt "$last" ]; then
  echo "[중단] 8000번 백엔드(PID $pid)가 $(date -r "$started" '+%m-%d %H:%M')에 떠서 마지막 backend 커밋($(date -r "$last" '+%m-%d %H:%M'))을 반영하지 않았다(재시작 필요)"; exit 1
fi
exit 0
