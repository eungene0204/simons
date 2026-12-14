#!/bin/bash
# 로컬 서버(프론트 3000·백엔드 8000)가 꺼져 있으면 켠다(2026-12-14 사용자 지시 — 서버가 꺼져 있다는 이유로 뉴스 전략을 거르지 않는다.
# 12-11~13 사흘이 그렇게 비었다).
# 사용: bash ensure_servers.sh [코드 폴더]   종료 코드 0=둘 다 응답, 1=아님(이유 출력).
# 포트를 누가 이미 잡고 있으면 새로 띄우지도 끄지도 않는다 — 다른 프로젝트·세션의 서버일 수 있다.
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="${1:-/Users/eugene/nullalgo/simons}"
LOG_DIR="$HOME/Library/Logs"

# launchd는 작업이 끝나면 같은 프로세스 그룹을 모두 종료하므로, 새 세션으로 떼어 띄운다(13시 작업·다음 날에도 쓴다).
start() {  # <포트> <npm 스크립트> <로그 이름>
  if lsof -tnP -iTCP:"$1" -sTCP:LISTEN >/dev/null 2>&1; then return; fi
  echo "[조치] $1 포트에 서버가 없어 켠다 (npm run $2, $ROOT)"
  python3 - "$ROOT" "$2" "$LOG_DIR/$3" <<'EOF'
import subprocess, sys
root, script, log = sys.argv[1:4]
with open(log, "ab") as out:
    subprocess.Popen(["npm", "run", script], cwd=root, stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)
EOF
}

bash "$HERE/check_servers.sh" >/dev/null 2>&1 && exit 0
start 8000 dev:backend nullstock-dev-backend.log
start 3000 dev nullstock-dev-frontend.log
for _ in $(seq 1 36); do  # 최대 약 3분(백엔드 워밍업·첫 컴파일)
  bash "$HERE/check_servers.sh" >/dev/null 2>&1 && { echo "[조치] 서버 두 개가 응답한다"; exit 0; }
  sleep 5
done
bash "$HERE/check_servers.sh"
echo "서버 로그: $LOG_DIR/nullstock-dev-backend.log · $LOG_DIR/nullstock-dev-frontend.log"
exit 1
