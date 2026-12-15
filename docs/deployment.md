# Simons 배포 가이드 — Vultr + Modal + Supabase 하이브리드

이 문서는 Simons의 **실제 운영 중인(as-built)** 배포 구성을 설명한다. 앱 전체는 **Vultr CPU 박스** 1대에 Docker Compose로 올리고, LLM(코치/NL파서/뉴스요약)은 **Modal 서버리스 GPU**에서 Ollama로, **백테스트 실행은 Modal 서버리스 CPU 워커**(`modal_backtest.py`, 2026-08-31~)에서 오토스케일로 처리한다. 앱 DB는 **Supabase Postgres**, 도메인은 **Namecheap**에서 구매해 Vultr IP로 DNS 연결했다.

> 관련 파일: [`Dockerfile`](../Dockerfile) · [`docker-compose.yml`](../docker-compose.yml) · [`Caddyfile`](../Caddyfile) · [`.dockerignore`](../.dockerignore) · [`modal_ollama.py`](../modal_ollama.py) · [`.env.production.example`](../.env.production.example) · [`.github/workflows/ci.yml`](../.github/workflows/ci.yml)

---

## 0. 핵심 결론 (요약)

- **앱**: Vultr CPU 전용 박스(GPU 없음) 1대 — Docker Compose로 web(Next.js)/backend(FastAPI)/scheduler/news 인프라(redis+postgres)/caddy 기동.
- **LLM**: 자체 GPU 호스팅 대신 **Modal 서버리스 GPU**(`modal_ollama.py`, L4, scale-to-zero)에서 Ollama로 서빙. 앱은 `OLLAMA_HOST` env 하나로 Modal 엔드포인트를 가리킨다.
- **DB**: 옛 SQLite(`prisma/prisma/dev.db`, 11GB)를 폐기하고 **Supabase Postgres**(Pro 플랜)로 완전 이관 완료(2026-07-09~10, fresh start — 과거 데이터는 이관하지 않음). Prisma(Next.js)와 Python 백엔드(`backend/db.py`, psycopg) 둘 다 같은 Postgres를 쓴다.
- **도메인/TLS**: **Namecheap**에서 구매한 `nullstock.im`을 Vultr IP로 A레코드 연결, Caddy가 Let's Encrypt로 자동 TLS 발급.
- **CI/CD**: GitHub Actions 단일 워크플로(`ci.yml`)가 테스트 통과 후 **main push마다 자동으로 Vultr에 SSH 배포 + `prisma migrate deploy`까지 실행**. 수동 배포 불필요.

### 왜 이 구성인가 (경위)

원래 계획은 "로컬 GPU 1대에 9B LLM까지 전부"(Hetzner 등 GPU 박스)였으나, 상시 가동 GPU 비용(€184/mo~) 대비 코치 트래픽이 산발적이라 낭비가 컸다. **LLM만 서버리스 GPU(Modal)로 분리**해 안 쓰면 0원(scale-to-zero)으로 만들고, 나머지(웹/백엔드/스케줄러/DB 클라이언트)는 **싼 CPU 박스(Vultr)** 에 남겼다. Next.js가 python을 직접 spawn하고 `data/` 파일을 fs로 읽는 모놀리스 구조라 웹·백엔드 분리는 여전히 불가능 — 이 부분은 원안과 동일하게 **합본 이미지 1개**를 web/backend/scheduler가 공유한다.

메인 DB는 원래 SQLite(로컬 파일, 앱과 같은 박스 필수)였으나, 트래픽 증가와 Postgres의 동시성·수평확장 이점 때문에 **Supabase Postgres로 이관**했다(§6). DB가 외부화되면서 "메인 DB가 로컬 파일이라 앱과 같은 박스 필수"라는 예전 제약은 사라졌지만, 여전히 python spawn·fs 읽기 구조 때문에 웹·백엔드는 한 박스에 남아 있다.

---

## 1. 아키텍처

```
┌──────────── Namecheap (도메인/DNS) ────────────┐
│  nullstock.im / www.nullstock.im               │
│  A 레코드 → 217.77.4.194                        │
└──────────────────────┬──────────────────────────┘
                        │
┌───────────────────────▼──────────────────────── Contabo 박스 (앱, CPU only) ─┐
│  217.77.4.194 · Ubuntu · 8 vCPU/24GB/300GB · /opt/simons                           │
│                                                                               │
│  Docker Compose (docker-compose.yml):                                        │
│    ├─ caddy        443/80 → web (Let's Encrypt 자동 TLS)                      │
│    ├─ web          Next.js (프론트 + API 라우트)                              │
│    ├─ backend      FastAPI + VirtualTrader — OLLAMA_HOST로 Modal 호출         │
│    ├─ scheduler    매일 21:00 KST 한국 OHLCV 동기화 (단일 인스턴스)           │
│    ├─ scheduler-us 매일 07:00 KST 미국 OHLCV 증분 + 12주 전량 재수집          │
│    ├─ redis        news_v2 celery 브로커 (backend가 워커 자체 spawn)          │
│    └─ postgres     news_v2 전용 로컬 Postgres (수집 현재 비활성화)            │
│                                                                               │
│  영속 볼륨(호스트 bind): ./data (parquet/json + chroma)                       │
└───────────────────────┬───────────────────────────────────────────────────────┘
                        │ OLLAMA_HOST (Modal-Key/Modal-Secret 프록시 인증)
┌───────────────────────▼──────────────────────── Modal (서버리스 GPU LLM) ────┐
│  app: simons-ollama · GPU: L4 · min_containers=0 (scale-to-zero)             │
│  https://eugene204--simons-ollama-ollama-server.modal.run                   │
│  모델: hf.co/unsloth/Qwen3.5-9B-GGUF:Q4_K_M (Ollama 네이티브 /api/chat, /v1) │
└───────────────────────────────────────────────────────────────────────────────┘
                        │ DATABASE_URL / DIRECT_URL (pgbouncer 풀러 경유)
┌───────────────────────▼──────────────────────── Supabase (Postgres, 앱 DB) ──┐
│  프로젝트 ref: ydyvilnpmiadinmsoecu · 리전: us-west-1 (N. California) · PG17 │
│  Pro 플랜 · 앱 메인 DB(Prisma 스키마) + Supabase Auth(구글 로그인)            │
│  Vultr가 IPv4-only라 Direct connection 불가 → 반드시 pooler 경유             │
└───────────────────────────────────────────────────────────────────────────────┘
```

**합본 이미지 1개**([`Dockerfile`](../Dockerfile))를 빌드해 web·backend·scheduler가 공유한다. Next.js가 `app/api/backtest/explain/route.ts`에서 `python backend/ai/xai_engine.py`를 spawn하고 여러 라우트가 `data/`를 fs로 읽기 때문에 웹·백엔드가 node+python+코드+데이터를 한 파일시스템에서 공유해야 해서다.

---

## 2. 인프라 구성 요소

### Contabo (앱 박스 — 2026-09-18 Vultr 45.77.214.226에서 이전)
| 항목 | 값 |
|---|---|
| IP | `217.77.4.194` |
| OS | Ubuntu 26.04 |
| 스펙 | Contabo Cloud VPS 8 — 8 vCPU / 24GB RAM / 300GB + swap 8G, US Central, $20.85/mo (구 Vultr `vhp-2c-4gb-amd` $24는 백테스트 1건도 못 담아 이전 — 박스 우선·Modal 백업) |
| 코드 경로 | `/opt/simons` (git, GitHub **deploy key** 등록됨) |
| SSH | `ssh -i ~/.ssh/vultr_simons root@217.77.4.194` (키 파일명은 이전 전 그대로). 로컬 `.env`의 `DATA_MIRROR_REMOTE`도 이 주소여야 한다 — 09-18~21 사이 옛 주소로 남아 `scripts/mirror_data.py` pull이 조용히 실패했다 |
| 방화벽 | 22(등록된 IP만)/80/443만 개방. 3000/8000/5432/6379는 외부 차단 |

GPU가 없으므로 로컬 LLM은 돌리지 않는다. 백테스트(vectorbt/optuna)·웹·스케줄러 CPU 워크로드만 처리한다.

### Modal (서버리스 GPU LLM)
| 항목 | 값 |
|---|---|
| 앱 이름 | `simons-ollama` (계정 profile: `eugene204`, `~/.modal.toml`) |
| 엔드포인트 | `https://eugene204--simons-ollama-ollama-server.modal.run` (proxy auth 필수) |
| GPU | L4, `min_containers=0`(scale-to-zero), `scaledown_window=300`초 |
| 모델 | `hf.co/unsloth/Qwen3.5-9B-GGUF:Q4_K_M` — 전 슬롯 단일 서빙(`modal_ollama.py` `MODELS`, 2026-08-03 9B 단일화) |
| Ollama 버전 | **0.32.14 핀** (`modal_ollama.py` `OLLAMA_VERSION` → install.sh `?version=`) — 로컬 dev(`brew install ollama`)와 같은 값 유지 |
| 소스 | [`modal_ollama.py`](../modal_ollama.py) — Ollama를 그대로 web_server로 노출(`/api/chat`, `/v1`) |
| 배포 | `modal deploy modal_ollama.py` |

> **2모델 구성(2026-07-21)**: AI 리포트(백테스트 총평)만 9B를 쓰도록 `SUMMARIZE_OLLAMA_MODEL`로 분리했다. 나머지(NL 파서/코치)는 `NL_OLLAMA_MODEL`(4B) 유지. Modal 볼륨에 두 모델을 모두 캐시하고, `.env`의 두 모델명이 각각 `MODELS`에 있어야 한다.
> **인터프리터 9B 승격(2026-07-26)**: 전략 인터프리터(strategy_conversation)는 전용 슬롯 `STRATEGY_INTERPRETER_MODEL`(9B)을 쓴다 — 미설정 시 `NL_OLLAMA_MODEL`로 폴백하므로 prod `.env`에 명시해야 shadow/primary가 9B로 돈다. 9B는 SUMMARIZE와 같은 모델이라 Modal 추가 배포 불요.
> **Ollama 버전 핀 실배선(2026-08-21)**: `OLLAMA_VERSION`은 "핀: 빌드 재현성" 주석과 함께 선언만 돼 있었고 설치 명령에 전달되지 않아, 이미지를 다시 빌드할 때마다 최신 Ollama가 깔렸다 — 프로덕션 0.30.8 vs 로컬 dev 0.30.7로 추론 스택이 조용히 어긋났다. 같은 프롬프트·같은 가중치 digest·temperature 0에서도 전략 해석이 갈려, 프로덕션만 `최대 보유 기간은 20거래일`을 `hold_period_days=20`에 정상 반영하고도 같은 표현을 `unsupported_features`에 이중 기입해 거짓 "지원하지 않아 전략에 반영하지 못했어요" 안내가 나갔다(3회 재생 완전 동일 — 결정적 재현). 수정: install.sh에 `OLLAMA_VERSION`을 실제로 전달하고 양쪽을 **0.32.14**로 통일. **올릴 때는 `brew upgrade ollama`와 `OLLAMA_VERSION`을 같은 커밋에서 함께 바꾼다.** 회귀 `backend/tests/test_modal_ollama_version_pin.py`(핀이 설치 명령에 전달되는지 소스 스캔). **결과: 배포 후 프로덕션에서 증상 소멸** — 같은 프롬프트 재생에 `unsupported_features=[]`(2회 동일). 즉 이 결함은 **CUDA 쪽 0.30.8에만** 있었고 0.32.14가 해소했다. 진단 중 "버전은 범인이 아니다"라고 본 것은 오판이었다 — 로컬은 0.30.7에서 이미 정상이라 버전을 올려도 아무것도 드러낼 수 없는 대조군이었다(로컬 KV 캐시 q8_0·flash attention을 Modal에 맞춰도 계속 정상). **로컬에서 재현되지 않는 prod 결함은 로컬을 아무리 흔들어도 반증되지 않는다 — 판정은 prod 쪽 변인을 직접 바꿔서만 가능하다.**
> **9B 단일화(2026-08-03)**: 분류·파서·코치 슬롯(`NL_OLLAMA_MODEL`)도 9B로 통합 — 4B는 bare enum JSON 파손(전수조사 34%)·해외기업명 테마 오분류가 실측돼 폐기. 세 슬롯이 전부 같은 9B이므로 Modal `MODELS`는 한 항목이다. 반영 순서: ① 앱 env 교체(9B는 이미 서빙 중이라 즉시 동작) ② `modal deploy`(MODELS에서 4B 제거 반영) ③ `modal run modal_ollama.py::remove_model --name hf.co/unsloth/Qwen3.5-4B-GGUF:Q4_K_M`(볼륨 정리).

**모델 전환/추가 절차(3단계)**:
1. `.venv/bin/modal run modal_ollama.py::download_model` — `MODELS`의 모든 모델을 볼륨(`simons-ollama-models`)에 캐시(~2분/모델)
2. `.venv/bin/modal deploy modal_ollama.py`
3. Vultr `/opt/simons/.env`의 `NL_OLLAMA_MODEL`/`SUMMARIZE_OLLAMA_MODEL`을 동일 모델명으로 변경 후:
   ```bash
   cd /opt/simons && docker compose up -d --no-build --no-deps --force-recreate backend web
   ```
   (`env_file`이라 `restart`가 아니라 `recreate` 필요. postgres/redis는 보존됨)

**콜드스타트 대응(중요 — 3중 방어)**: scale-to-zero 컨테이너로의 첫 POST는 body가 유실되므로 다음이 모두 필요하다.
- **Body 없는 GET `/api/tags`로 선warmup**한 뒤 POST(`_ollama_ensure_warm`, 예산 200초)
- 네이티브 `/api/chat` 사용 + `think:false` + `options.num_ctx=16384`(`/v1` 엔드포인트는 num_ctx 무시하므로 반드시 `/api/chat`)
- Next 프록시(`lib/server/backend.ts`)는 Node 내장 fetch(undici) 기본 `headersTimeout=300s`를 우회하기 위해 **undici 자체 `Agent({headersTimeout:0, bodyTimeout:0})`** 사용, `COACH_TIMEOUT_MS=560000`

콜드 e2e 실측: 첫 요청 ~90~320초(모델 크기·컨테이너 상태에 따라), 5분 내 재요청은 웜(수초).

### Modal (서버리스 CPU 백테스트 워커) — 2026-08-31 추가
| 항목 | 값 |
|---|---|
| 앱 이름 | `simons-backtest` |
| 엔드포인트 | `https://eugene204--simons-backtest-run-backtest.modal.run` (proxy auth 필수 — LLM과 같은 `MODAL_KEY`/`MODAL_SECRET`) |
| 컨테이너 | CPU 8코어/16GB, 컨테이너당 요청 1개, `min_containers=0`, `max_containers=64`, `scaledown_window=600`초 |
| 소스 | [`modal_backtest.py`](../modal_backtest.py) — `BacktestEngine.run_backtest`를 FastAPI 엔드포인트로 노출 |
| 데이터 | Volume `simons-backtest-data` (ohlcv/ohlcv-us/fundamentals/메타 JSON). **정본=박스 `/opt/simons/data`** — 갱신은 아래 자동 동기화가 반영 |
| 배포 | `.venv/bin/modal deploy modal_backtest.py` |

**왜**: 백테스트는 "버튼 누르는 순간 터지는" CPU 부하라 상시 박스 증설로는 동시 50건을 감당할 수 없다(2 vCPU 박스는 10명 테스트용). Modal 오토스케일이 요청 수만큼 컨테이너를 늘려 각 백테스트가 전용 코어로 병렬 실행된다(실측 1건 ≈ 10~20 코어·초, 120종목·5Y).

**백엔드 배선**: `backend/backtest_executor.py`가 디스패치한다 — `.env`에 `BACKTEST_EXECUTOR=modal` + `BACKTEST_REMOTE_URL=<엔드포인트>`가 있을 때만 원격, 아니면 종전 그대로 인프로세스(로컬 dev 무변경). **원격 실패는 로컬로 재시도하지 않는다**(에러로 드러냄).

**단일 백테스트 박스 우선(2026-09-17)**: `BACKTEST_LOCAL_SLOTS=N`이면 박스가 단일 백테스트를 최대 N건 동시에 직접 돌리고, 넘치는 요청만 Modal로 보낸다(기본 0 = 전부 Modal). 최적화·워크포워드는 칸과 무관하게 Modal. **칸을 열기 전 확인**: ① 박스 메모리 — **박스에서 직접 재고**(같은 요청이 Mac보다 크게 나온다) 앱 ~2GB를 더해 칸 수를 정한다. 2026-09-18 Contabo 8c/24GB 실측(워커 3): ETF 3Y 3.5GB·KOSPI200 5Y 7.6GB·KOSPI200 full 15.5GB·전체시장 5Y 16.2GB·전체시장 full 20GB 초과 → 1칸 + `BACKEND_MEM_LIMIT=19g` ② 워커가 박스와 같은 커밋으로 배포돼 있어야 한다(`modal app history simons-backtest`의 Commit) — 어긋나면 같은 전략이 장소에 따라 다른 답을 낸다. 원격 호출은 Modal 150초 303 리다이렉트를 따라간다.

**원격 경로(2026-08-31 확장)**: `/backtest`·`/strategy/backtest-stream`(단일 실행) + `/optimize`·`/walk-forward`·`/walk-forward/stream`(장시간 잡). 가상매매(VirtualTrader)만 박스 인프로세스로 남는다. 잡 엔드포인트 URL은 `BACKTEST_REMOTE_URL`의 `run-backtest` 슬러그 치환으로 파생(별도 env 불요 — Modal 웹 URL이 함수명과 1:1이라 가능, `backtest_executor.job_url`). 잡 워커는 16코어/24GB·timeout 3700s(`walk_forward_timeout_s` 3600 + 여유)이고, 컨테이너의 `os.cpu_count()`가 호스트 코어를 보는 함정 때문에 **창 병렬 4 × 창당 Phase1 풀 3을 명시 고정**한다(`modal_backtest.py` `WFA_ENV`). `/walk-forward/stream`은 워커가 인프로세스와 동일한 SSE 이벤트를 만들고 백엔드는 바이트 그대로 통과(proxy)시킨다 — 백엔드가 연결을 끊으면 워커 finally에서 협조적 취소가 발동한다. 잡 동일성은 `qa_backtest_modal_equivalence.py --jobs`(WFA grid + 최적화 optuna seed=42 — 둘 다 결정적)로 대조한다.

**데이터 자동 동기화(2026-08-31)**: 일일 갱신(KR 21:00·US 07:00 KST)이 Volume에 자동 반영되도록
박스 호스트 cron(`/etc/cron.d/simons-modal-sync`)이 30분마다 `scripts/auto_sync_modal_backtest_data.sh`를
돌린다 — 감시 대상(ohlcv/ohlcv-us/fundamentals/index/최상위 JSON)의 mtime이 지난 동기화 이후이고
**15분 이상 잠잠할 때만**(쓰기 도중 절단 방지) `sync_modal_backtest_data.sh`를 실행하고 스탬프
(`/var/lib/simons-modal-sync.stamp`)를 갱신한다. 변경 없으면 no-op. 로그 `/var/log/simons-modal-sync.log`.
Modal CLI는 호스트 `/opt/modal-cli/bin/modal`(venv), 인증은 호스트 `~/.modal.toml`(CLI 토큰 —
`.env`의 `MODAL_KEY`(wk-)는 proxy 전용이라 CLI 인증에 못 쓴다). **박스 재구축 시 cron 파일·
modal-cli venv·~/.modal.toml 세 가지를 다시 설치해야 한다.**

**시장지수 파케이(2026-09-13)**: `data/index/{KOSPI,KOSDAQ}.parquet`는 `sync_data.py`가 매일 6단계에서
`backend/scripts/backfill_index_history.py`로 갱신한다(토스 Open API 최근 200봉 upsert). 파일이 없으면
같은 호출이 자동으로 전체 백필(토스 2014-07~ + KIS 1996~2014-06, 약 2~3분)을 하므로 배포 후 첫 야간
sync에서 채워지고, cron 감지기가 `index/`를 Modal 볼륨에 올린다. 즉시 필요하면 박스에서 수동 실행:
`docker compose exec -T backend python3 /app/backend/scripts/backfill_index_history.py --full`.

**결과 동일성 계약**: Modal 워커는 앱 박스와 **같은 `uv.lock`**에서 설치한다 — `requirements-modal.txt`가 그 잠금에서 내보낸 파생물이고, `modal_backtest.py`가 그 파일을 이미지에 설치한다(Python 3.11 · numpy 2.4.4 · scipy 1.17.1 · numba 0.67.0 · vectorbt 1.0.0 …). 전이 의존까지 자동으로 같은 값이므로 손으로 실측해 옮겨 적을 일이 없다. 의존성을 올릴 때는 `uv lock` 뒤 `bash scripts/export_modal_requirements.sh`를 돌려 **같은 커밋에서 함께** 올리고(가드: `backend/tests/test_modal_requirements_export.py`), 전환·업그레이드 전 반드시 전수 대조:
```bash
# ① 기준 덤프(박스 x86·정본 데이터에서): 
docker compose exec -T backend python3 /app/scripts/qa_backtest_modal_equivalence.py --dump /tmp/eq_dump.json
# ② 대조(어디서든, MODAL_KEY/SECRET env): 
python3 scripts/qa_backtest_modal_equivalence.py --compare eq_dump.json --url <워커 URL>   # 불일치 0이어야 함
```

### Supabase (앱 DB + Auth)
| 항목 | 값 |
|---|---|
| 프로젝트 ref | `ydyvilnpmiadinmsoecu` |
| 리전 | us-west-1 (N. California) — Vultr가 미국 서부(시애틀 인근)라 맞춤 선택 |
| 플랜 | Pro |
| PG 버전 | 17.6 |
| 용도 | Prisma 메인 스키마(앱 DB) + Supabase Auth(구글 로그인) |

**연결은 반드시 pooler 경유** — Vultr 박스가 IPv4-only라 Supabase Direct connection(IPv6)을 못 쓴다.
- `DATABASE_URL` (런타임) = **Transaction pooler**, 포트 6543, `?pgbouncer=true`
- `DIRECT_URL` (마이그레이션/Prisma `directUrl`) = **Session pooler**, 포트 5432
- 형식: `postgresql://postgres.<ref>:<password>@aws-0-us-west-1.pooler.supabase.com:<port>/postgres`

Python 백엔드는 `backend/db.py`(psycopg v3 어댑터, sqlite3와 유사한 인터페이스)로 동일 DB에 접근한다. 이관은 **fresh start**(옛 SQLite 데이터 이관 안 함) + **뉴스 DB는 이관 대상에서 제외**(수집 자체가 중단 상태라 로컬 postgres 컨테이너에 그대로 둠).

### Namecheap (도메인/DNS)
- 도메인 `nullstock.im`을 Namecheap에서 구매.
- Namecheap DNS에 A레코드: `www.nullstock.im`, `nullstock.im`(apex) 둘 다 → `217.77.4.194`.
- TLS는 Namecheap이 아니라 **Caddy가 Let's Encrypt로 자동 발급**(HTTP-01 챌린지) — Namecheap 쪽은 DNS만 담당.
- `.env`: `DOMAIN=www.nullstock.im`, `APEX_DOMAIN=nullstock.im`([`Caddyfile`](../Caddyfile)이 apex→www 301 리다이렉트 처리).
- ⚠️ **raw IP로는 ACME 발급 불가** — DNS가 해석되기 전에 컨테이너를 띄우면 Let's Encrypt 요청이 반복 실패해 rate limit 위험. DNS 전파 확인 후 `DOMAIN` 설정할 것.

---

## 3. 사전 준비물

### 발급/확보할 키 (`.env` — [`.env.production.example`](../.env.production.example) 참고)
| 변수 | 용도 |
|---|---|
| `OLLAMA_HOST` | Modal Ollama 엔드포인트 |
| `MODAL_KEY` / `MODAL_SECRET` | Modal proxy auth (웹 콘솔 Settings에서 발급) |
| `NL_OLLAMA_MODEL` | 분류/파서/코치용 모델 — Modal이 서빙 중인 모델명과 반드시 동일(9B, 2026-08-03 단일화) |
| `SUMMARIZE_OLLAMA_MODEL` | AI 리포트(백테스트 총평) 전용 모델(9B). 미설정 시 `NL_OLLAMA_MODEL`로 폴백. Modal `MODELS`에 포함돼야 함 |
| `STRATEGY_INTERPRETER_MODEL` | 전략 인터프리터(strategy_conversation) 전용 모델(9B). 미설정 시 `NL_OLLAMA_MODEL`로 폴백 — shadow/primary 모두 이 슬롯을 읽으므로 prod에 명시 필수 |
| `STRATEGY_INTERPRETER_MODE` | 초기 파스 해석 주체. **코드 기본값 `primary`(2026-07-26 승격)** — prod도 `primary`(2026-07-26 사용자 결정: 레거시 파서는 코드 보존·사용 중지, 테스트 단계라 scale-to-zero 유지 — 콜드스타트 시 첫 파스 ~2분 수용, keep-warm 불요). `shadow`(레거시가 응답+LLM 관측)·`off`(레거시 전용)는 롤백용 |
| `DATABASE_URL` / `DIRECT_URL` | Supabase Postgres (transaction/session pooler) |
| `NEWSV2_PG_PASSWORD` | 로컬 news_v2 Postgres 컨테이너 비밀번호 |
| `KRX_API_KEY` | KRX 시세 |
| `KIS_APP_KEY` / `KIS_APP_SECRET` | 한국투자증권 API(자동매매) |
| `DART_API_KEY` | DART 공시 |
| `PUBLIC_DATA_SERVICE_KEY` | 공공데이터포털 |
| `NAVER_CLIENT_ID` / `NAVER_CLIENT_SECRET` | 네이버 API 허브 검색 — 용어 그라운딩(FR-STR-069) 학습 레인. **없으면 그라운딩이 비활성화돼 어휘집에 없는 테마가 prod에서만 미지원으로 끝난다**(2026-09-16 '석유 관련주' 사고). 박스 `.env`가 비어 있으면 CI 배포가 GitHub Secrets에서 주입한다(§9 CI/CD) |
| `NEXT_PUBLIC_SUPABASE_URL` / `NEXT_PUBLIC_SUPABASE_ANON_KEY` | 프론트 Supabase Auth(구글 로그인) — **빌드 타임에 번들 인라인**이라 값 채운 뒤 반드시 재빌드 |
| `TOSS_SECRET_KEY` / `NEXT_PUBLIC_TOSS_CLIENT_KEY` | 토스페이먼츠 자동결제·빌링(유료 플랜 정기 구독). 실결제 전 테스트 키→**빌링 계약된** 라이브 상점 키로 교체 필수(§9). `NEXT_PUBLIC_TOSS_CLIENT_KEY`는 **빌드 타임 번들 인라인**(Dockerfile ARG + compose build args 배선) — 값 변경 시 재빌드 필수 |
| `JWT_SECRET`, `SCHEDULER_SECRET` | 인증/스케줄러 보호(임의 난수) |
| `DOMAIN`, `APEX_DOMAIN` | Caddy TLS 대상 도메인 |

---

## 4. 서버 초기 셋업 (Vultr)

```bash
# OS: Ubuntu 26.04

# 1) 방화벽: 22(본인 IP), 80, 443만
# 2) swap (빌드 OOM 방지)
sudo fallocate -l 8G /swapfile && sudo chmod 600 /swapfile
sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab

# 3) Docker
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER   # 재로그인
```

> GPU 박스가 아니므로 NVIDIA 드라이버·Ollama 호스트 설치는 불필요 — LLM은 전부 Modal에서 서빙한다.

---

## 5. 소스 · 데이터 시드

```bash
sudo mkdir -p /opt/simons && cd /opt/simons
git clone <REPO_URL> . # 또는 GitHub deploy key로 clone
```

### DB 시드는 불필요
Supabase는 fresh start로 이관했으므로 SQLite 백업/rsync 같은 시딩 절차가 없다. 스키마는 배포 시 CI/CD가 `prisma migrate deploy`로 자동 적용한다(§8).

### parquet 데이터 동기화
정본(source of truth)은 프로덕션 박스 자신이다. 로컬 개발 환경에서 프로덕션 데이터를 당겨오려면:
```bash
npm run pull-data          # scripts/mirror_data.py — 프로덕션 → 로컬
npm run pull-data:check    # 드라이런
```
`.env`의 `DATA_MIRROR_REMOTE=root@45.77.214.226:/opt/simons` / `DATA_MIRROR_SSH_KEY`가 대상을 지정한다. **프로덕션에는 이 두 변수를 절대 설정하지 말 것**(자기 자신을 미러하게 됨).

---

## 6. 환경변수 (`.env`)

`.env.production.example`을 `/opt/simons/.env`로 복사 후 값을 채운다(커밋 금지):

```dotenv
# --- LLM (Modal 서버리스 GPU) ---
OLLAMA_HOST=https://eugene204--simons-ollama-ollama-server.modal.run
MODAL_KEY=wk-...
MODAL_SECRET=ws-...
NL_OLLAMA_MODEL=hf.co/unsloth/Qwen3.5-9B-GGUF:Q4_K_M

# --- 앱 DB (Supabase Postgres, pooler 경유) ---
DATABASE_URL=postgresql://postgres.ydyvilnpmiadinmsoecu:<password>@aws-0-us-west-1.pooler.supabase.com:6543/postgres?pgbouncer=true
DIRECT_URL=postgresql://postgres.ydyvilnpmiadinmsoecu:<password>@aws-0-us-west-1.pooler.supabase.com:5432/postgres

# --- 뉴스 Postgres (박스 내 로컬 컨테이너 — Supabase 아님) ---
NEWSV2_PG_PASSWORD=<random>

# --- 프론트 Supabase Auth ---
# ⚠ 빌드 타임 인라인 — 값 채운 뒤 반드시 docker compose build 재실행
NEXT_PUBLIC_SUPABASE_URL=https://ydyvilnpmiadinmsoecu.supabase.co
NEXT_PUBLIC_SUPABASE_ANON_KEY=<anon-key>

# --- 토스페이먼츠(유료 플랜 정기 구독 — 자동결제/빌링 계약된 MID 키) ---
TOSS_SECRET_KEY=<live-secret-key>
NEXT_PUBLIC_TOSS_CLIENT_KEY=<live-client-key>

# --- 외부 API ---
KRX_API_KEY=...
KIS_APP_KEY=...
KIS_APP_SECRET=...
DART_API_KEY=...
PUBLIC_DATA_SERVICE_KEY=...

# --- 시크릿 ---
JWT_SECRET=<random>
SCHEDULER_SECRET=<random>

# --- 도메인(Namecheap DNS → Caddy 자동 TLS) ---
DOMAIN=www.nullstock.im nullstock.im
APEX_DOMAIN=nullstock.im

# --- 기동 데드락 가드 (필수! §7) ---
KMP_DUPLICATE_LIB_OK=TRUE
OMP_NUM_THREADS=1
POLARS_MAX_THREADS=1

# --- 워크포워드·최적화 성능 (선택, FR-BT-049c) ---
# WALK_FORWARD_WORKERS: 창 단위 병렬 워커 수(1=순차). 없으면 min(cpu-1, 8, 창 수) — 2 vCPU 박스는 자동으로 순차.
# 워커마다 엔진+데이터 캐시+Phase1 캐시를 따로 가지므로 코어 수와 메모리(워커당 ~1GB+)를 함께 본다.
# BACKTEST_PREP_CACHE_MB: 최적화 세션 Phase1 캐시 예산(기본 2048; 병렬이면 워커 수로 나눠 배분).
# BACKTEST_PHASE1_THREADS: 백테스트 1회의 종목별 Phase1 스레드 상한(기본 cpu+4; 워커에서는 코어÷워커·최대 4로 자동).
# BACKTEST_PHASE1_WORKERS: 모든 백테스트의 종목별 준비 계산(Phase1)을 나눠 도는 상주 프로세스 풀 크기.
#   기본 min(cpu-1, 8) — 2 vCPU는 1(=풀 없음, 스레드 경로). 워커당 상주 RSS ~0.5GB + 자기 샤드의 parquet 캐시.
# BACKTEST_PHASE1_POOL_MIN_SYMBOLS: 이 수 미만 종목은 풀을 안 쓴다(기본 8).
# WALK_FORWARD_WORKERS=4
```

---

## 7. 기동 데드락 가드 (필수)

이 가드 3종이 없으면 백엔드가 startup에서 **무한정지**한다(XGBoost OpenMP 충돌, Polars rayon latch). `.env`에 반드시 포함 — compose가 backend에 주입한다.

```
KMP_DUPLICATE_LIB_OK=TRUE   # OpenMP 중복 로드 segfault 회피
OMP_NUM_THREADS=1
POLARS_MAX_THREADS=1        # AI 인프로세스 백테스트 polars 무한정지 회피
```

---

## 8. Docker 빌드 & 기동 / CI-CD 자동배포

수동 기동(최초 셋업 또는 긴급 시):
```bash
docker compose build      # 합본 이미지(node+python) 빌드
docker compose up -d      # 전체 기동
npx prisma migrate deploy # 스키마 반영 (Supabase Postgres, shadow DB 불필요)
docker compose logs -f backend
```

**자동 배포**는 main push 또는 수동 배포에 연결된 CI 커밋을 사용한다. 프론트 테스트와 운영 빌드, 백엔드 검사, 엔진 버전 검사가 통과해야 시작한다. 서버 파일 잠금 안에서 새 main과 CI SHA가 일치할 때만 해당 SHA를 체크아웃한다. 운영 합본 이미지에 SHA를 붙이고 기동한 web·backend·두 스케줄러의 이미지 ID를 검증한다.

Caddy의 운영 도메인과 TLS를 통해 한국 연구노트 `/notes/myth-01-breakout-chasing`를 읽고 수익률 −65.74%와 최대 낙폭 −87.11%를 대조한다. web 컨테이너에서 백엔드 상태 응답도 확인한다. 준비 중에는 재시도하며 제한을 넘기면 배포 작업이 실패한다. 이 경로는 DB에 발행된 전략 결과를 조회한다. 전략을 새로 계산하거나 사용량을 소비하지 않는다.

기동 전 실행 중인 web 이미지에 `simons-app:previous` 태그를 보존한다. 배포 실패 시 운영자가 직전 코드와 현재 DB 마이그레이션의 하위 호환성 및 Compose 설정을 확인한 뒤, 호환되는 경우 서버에서 `docker tag simons-app:previous simons-app:latest`, `docker compose up -d --no-build` 순으로 복귀하고 같은 HTTPS 결과 검사를 반복한다. 스키마 역마이그레이션은 자동 실행하지 않는다.

- 필수 GitHub Secrets: `VULTR_SSH_HOST`(=45.77.214.226), `VULTR_SSH_USER`, `VULTR_SSH_KEY`, `NAVER_CLIENT_ID`, `NAVER_CLIENT_SECRET`.
- **자격증명 주입(2026-09-16)**: 박스 `.env`는 수동 관리라 키 하나가 누락돼도 배포는 성공하고 해당 기능만 조용히 죽는다 — 실제로 검색 학습 레인이 그렇게 죽어 있었다. 배포 스크립트가 `NAVER_CLIENT_ID`/`NAVER_CLIENT_SECRET`이 **없거나 값이 비어 있을 때만** 시크릿 값으로 다시 쓴다(박스 수동 값 우선 — 로테이션은 수동). 기동 직후 `docker compose exec backend`로 레인 상태 한 줄(`검색 학습 레인 활성 — 어휘집 N개 용어`)을 배포 로그에 남긴다.

**서비스 구성**([`docker-compose.yml`](../docker-compose.yml)):

| 서비스 | 역할 | 비고 |
|---|---|---|
| `web` | Next.js (프론트 + API 라우트) | python spawn·fs 위해 `data` 볼륨 공유 |
| `backend` | FastAPI + VirtualTrader | `OLLAMA_HOST`로 Modal 접속, Supabase Postgres에 DB 접근 |
| `scheduler` | 매일 OHLCV 동기화 + 종목 마스터 갱신 | **단일 인스턴스**(중복 금지). 가격 동기화 뒤 `backend/scripts/refresh_stock_master.py`가 돌아 시점 유니버스 정본을 최신화한다 — 낡으면 그 뒤 상장폐지된 종목이 백테스트 유니버스에서 빠져 생존 편향이 되살아난다(FR-VM-067b) |
| `redis`, `postgres` | 뉴스(news_v2) 인프라 | postgres는 **로컬 컨테이너**(Supabase 아님). 뉴스 수집은 현재 `NEWSV2_COLLECTION_ENABLED=false`로 비활성 |
| `caddy` | TLS 리버스 프록시 | 443/80 → web:3000, Namecheap DNS 대상 도메인에 Let's Encrypt |

> 뉴스 celery 워커/스케줄러는 별도 서비스가 아니라 `backend`가 startup에서 직접 spawn한다(이중 디스패치 방지).

> **합본 이미지**: 파이썬은 Debian 패키지가 아니라 uv가 받는 3.11이고(Modal 워커·CI와 같은 버전), 의존성은 `uv sync --frozen --no-default-groups`로 `uv.lock`에서 재현한다. mlx-lm은 `pyproject.toml`의 mac 그룹에 `sys_platform == 'darwin'` 마커로 묶여 있어 리눅스 빌드에 애초에 들어오지 않는다(종전엔 사람이 지켜야 하는 규칙이었다). torch는 `[tool.uv.sources]`가 리눅스에서만 pytorch-cpu 인덱스를 보게 해 `+cpu` 휠로 깔린다(Modal에만 GPU가 있으므로 앱 박스엔 CPU torch로 충분).

---

## 9. 배포 전 체크리스트

- [ ] `curl <Modal 엔드포인트>/api/tags`가 Modal-Key/Modal-Secret 헤더로 200 응답(모델 목록에 `NL_OLLAMA_MODEL`·`SUMMARIZE_OLLAMA_MODEL` 두 모델 모두 포함)
- [ ] `uv.lock`이 `pyproject.toml`과 정합(`uv lock --check`) — 어긋나면 `uv sync --frozen`이 실패해 이미지 빌드가 멈춘다
- [ ] Supabase `DATABASE_URL`(6543+pgbouncer)/`DIRECT_URL`(5432) pooler 경유로 설정, Direct connection 아님
- [ ] `data/`(parquet + chroma) 준비(`npm run pull-data` 또는 스케줄러가 채움)
- [ ] §7 데드락 가드 3종 주입
- [ ] `.env`의 `DOMAIN`/`APEX_DOMAIN` 지정 + Namecheap DNS가 Vultr IP로 해석됨을 확인 후 기동(TLS rate limit 방지)
- [ ] 방화벽 80/443만 개방(3000/8000/5432/6379 비공개)
- [ ] 토스페이먼츠 **자동결제(빌링) 계약 완료된 상점의 라이브 키**로 교체 — 테스트 키로 실결제 불가, 빌링 미계약 키는 `NOT_SUPPORTED_METHOD` 에러
- [ ] prod DB에 빌링 마이그레이션 적용 확인(`User.tossBillingKey`/`subscriptionPlanId`/`nextBillingAt`/`subscriptionCanceledAt`/`billingFailCount` — CI 배포는 마이그레이션을 실행하지 않음)
- [ ] GitHub Secrets(`VULTR_SSH_HOST/USER/KEY`, `NAVER_CLIENT_ID/SECRET`) 등록 확인
- [ ] 배포 로그 마지막 줄이 `검색 학습 레인 활성`인지 확인(비활성이면 그라운딩이 죽은 채 서비스가 돈다)

---

## 10. 백업

### Supabase Postgres (앱 DB)
Pro 플랜의 자동 백업(일별/PITR, 플랜 조건에 따름)에 의존. 별도 스크립트 불필요 — 예전 SQLite Litestream 방식은 이관 후 폐기.

### 격리 복구 훈련 (2026-11-19)

저장소 루트에서 `PATH="/opt/homebrew/opt/postgresql@17/bin:$PATH" uv run --frozen python ops/recovery_drill.py`를 실행한다. 운영 앱 DB의 public 스키마를 읽기 전용 일관 스냅샷으로 덤프한다. 임시 PostgreSQL은 전용 Unix 소켓에서만 접속을 받으며 훈련 종료 후 덤프와 클러스터를 제거한다. 한국 시세 파일은 로컬 미러에서 복사한다.

- DB 복구 기준 시각은 **2026-11-19 05:19:37 KST**. 원본 스냅샷과 복원본에서 전략 425개, 백테스트 이력 403개, 결과 423개, 전략과 연결된 이력 235개·결과 423개, 고정 공개 연구노트 1개가 일치했다.
- 덤프 준비 후 새 DB 초기화부터 복원·대조와 한국 시세 파일 **5,158개**의 복사·SHA-256·Parquet 행 존재 확인까지 **11.5초**가 걸렸다. 이 시간에는 덤프 생성, 서버 재조달, 서비스 재기동이 빠져 있다.
- Supabase 관리형 백업 보존 기간, Auth 스키마, 실제 장애 시 허용 손실과 서비스 재개 시간은 별도 측정 대상이다.

### 로컬 news Postgres
`postgres` 컨테이너(`pgdata` 볼륨)는 뉴스 수집이 비활성 상태라 우선순위 낮음. 필요 시 `pg_dump` 또는 재생성(수집 재개 시 재구축 가능).

### parquet/chroma (`data/`)
`npm run pull-data`(프로덕션이 정본) 또는 재수집 스크립트로 재생성 가능 — 우선순위 낮음.

---

## 11. 운영

```bash
# 수동 재배포(보통은 git push main으로 자동)
git pull && docker compose build && docker compose up -d
npx prisma migrate deploy        # 스키마 변경 시(자동배포는 이미 포함)

# 로그 / 상태
docker compose logs -f <service>
docker compose ps
curl -s http://localhost:8000/model/status   # Modal LLM 연결 상태

# LLM 모델 전환은 §2 "모델 전환 절차(3단계)" 참고
```
- `restart: unless-stopped`로 크래시 자동 복구
- VirtualTrader는 backend 컨테이너 내부 동작 → backend 살아있으면 함께 동작

---

## 12. 스케일 한계 / 향후 과제

- **Modal 콜드스타트(~90~320초)**: scale-to-zero 트레이드오프. 완화책(GET warmup, num_ctx, undici 타임아웃)은 이미 적용됨(§2). 더 줄이려면 `scaledown_window` 상향(상시과금↑) 또는 `min_containers=1`.
- **Vultr 2 vCPU**: 백테스트 동시 처리량이 코어 수에 비례. 느려지면 인스턴스 리사이즈. 워크포워드는 창 단위 프로세스 병렬(`WALK_FORWARD_WORKERS`)을 지원하므로 코어를 늘리면 창 수만큼 벽시계가 줄어든다(2 vCPU에서는 자동 순차). Phase1은 GIL에 묶여 **스레드로는 안 빨라지고 프로세스로만** 빨라진다 — 인스턴스 리사이즈 시 코어 수가 곧 병렬도다(`BACKTEST_PHASE1_WORKERS` 상주 풀이 모든 백테스트를 코어 수만큼 나눠 돈다: 실측 KOSPI200 5Y 3.9s→1.3s(8워커)). GPU는 현 엔진(종목별 pandas 지표·순차 체결 루프·numba)에 붙일 자리가 없다(`docs/walk_forward_performance.md`).
- **앱 수평 확장**: DB는 이미 Postgres(Supabase)로 외부화되어 있어 이전보다 수월하지만, **VirtualTrader·scheduler는 반드시 단일 워커**로 유지해야 한다(중복 주문/중복 동기화 방지) — 여러 대로 늘리려면 이 두 서비스만 별도 분리.
- **뉴스 시스템**: 현재 수집 비활성(`NEWSV2_COLLECTION_ENABLED=false`). 재개 시 로컬 postgres 컨테이너 부하·Supabase 통합 여부를 재검토.

지금 단계에선 위 모두 YAGNI. 병목이 실제로 보일 때 대응한다.

## Mac + Cloudflare Tunnel 운영 (2026-12-15)

공개 `nullstock.im`과 `www.nullstock.im`을 Namecheap에서 Cloudflare DNS로 위임했다. 두 공개 호스트는 Cloudflare의 `nullstock-mac` 터널을 통해 Mac의 `127.0.0.1:3300` 웹 서비스로 연결된다. 백엔드는 Docker 내부 네트워크와 Mac 루프백에서 접근한다. 기존 개발 FastAPI를 종료해 운영 DB의 가상거래 루프가 중복되지 않도록 했다.

현재 작업 폴더 `/Users/eugene/nullalgo/simons`를 운영 이미지의 빌드 컨텍스트로 사용한다. 별도의 코드 체크아웃이나 Git 푸시를 기다리지 않는다. 사용자 LaunchAgent `im.nullstock.workspace-deploy`가 30초마다 저장된 소스 변경을 확인하고, 두 번 연속 같은 상태일 때 새 이미지를 빌드한다. 빌드 중 소스가 바뀌면 해당 이미지는 배포하지 않는다. 운영 이미지는 현재 작업 파일을 사용하므로 커밋 전 변경도 반영된다.

빌드가 끝나면 web·backend·KR 스케줄러를 새 이미지로 교체한다. 이미지와 백엔드 상태, 고정 한국 연구노트 결과를 확인하고, 기동 검증에 실패하면 직전 이미지로 복구한다. 실패한 소스 상태는 새 변경이 있거나 수동 재시도를 할 때 다시 배포한다. 수동으로 지금 배포하려면 아래 명령을 실행한다.

```sh
/usr/bin/python3 ~/.local/share/nullstock/deploy-workspace.py --now
```

운영 비밀 설정과 배포 파일은 `~/.local/share/nullstock`에 있다. 기존 release 경로는 운영 SQLite·트레이스 마운트에 사용한다. 시세는 `runtime-data` 볼륨을 사용한다. Docker Desktop과 macOS 로그인 세션이 실행 중이어야 운영 프로세스와 사용자 LaunchAgent가 동작한다.

GitHub Actions의 기존 Contabo SSH 배포 작업을 제거했다. PR 및 `main` 푸시에서 기존 검사 작업이 실행된다. Git에는 기록할 파일만 스테이징하고 평소처럼 커밋·푸시한다. CI 결과와 Mac의 직접 배포는 서로를 기다리지 않는다.

운영 Supabase DB에 읽기 전용으로 접속했다. 운영 빌드, 백엔드 상태 HTTP 200, 두 공개 호스트의 HTTPS 연구노트 HTTP 200과 수익률 −65.74%, 최대 낙폭 −87.11%를 확인했다. 로컬 DNS 캐시가 이전 주소를 반환해 공개 리졸버가 반환한 Cloudflare IP를 사용해 검증했다. 운영 앱은 Supabase 기본 프로젝트 도메인으로 Google OAuth를 시작하며 Google로의 HTTP 302와 Supabase 콜백 주소를 확인했다. 실제 계정 로그인과 앱 세션 생성은 별도로 확인해야 한다.

전환 직후 Mac의 기본 DNS(168.126.63.1)는 `www`에 이전 Contabo 주소를 반환해 Chrome에서 접속이 실패했다. Cloudflare 공개 DNS에서 받은 주소로 두 홈의 HTTPS 200을 확인했다. DNS 이전 검증에서는 기본 시스템 리졸버와 공개 리졸버의 응답을 함께 검사하고, 기본 리졸버가 이전 주소를 돌려주는 동안 일반 접속 검증은 보류 상태로 기록한다.

### Mac 연결 장애 안내

Cloudflare Worker `nullstock-offline`을 `nullstock.im/*`과 `www.nullstock.im/*`에 적용했다. 브라우저 문서 GET 요청에서 터널 장애(HTTP 530) 등 원본 연결 오류가 발생하면 한국어 안내를 HTTP 503으로 반환한다. 안내 응답은 캐시하지 않으며 일반 응답과 API·정적 파일 요청을 원본으로 전달한다. 작업 파일은 `~/.local/share/nullstock/edge`에 두었다. 다시 배포할 때는 그 디렉터리에서 `npx --yes wrangler deploy`를 실행한다.

로컬에서 정상 응답, 리다이렉트, 404, 502, 터널 530, 연결 예외, API, 정적 요청을 검증했다. 배포 후 두 공개 주소의 연구노트가 응답하고 기준 성과값이 일치하는 것을 확인했다. 운영 터널의 연결을 유지한 상태에서 검증했다.

### Mac 네이티브 MLX 추론

운영 web과 backend의 OpenAI 호환 요청을 `http://host.docker.internal:8182/v1`로 보낸다. 기존 클라이언트의 설정 이름과 로그에는 `OPENROUTER` 표기가 남지만 URL은 Mac의 로컬 게이트웨이로 고정되며 운영 인증에는 로컬 토큰을 사용한다. 외부 모델 폴백 목록과 EXAONE 키를 비우고, 호환 클라이언트의 Ollama 폴백 주소는 컨테이너 루프백의 미사용 포트로 지정했다.

`im.nullstock.mlx` 사용자 LaunchAgent가 네이티브 `mlx-vlm`에서 `mlx-community/Qwen3.6-35B-A3B-4bit`를 실행한다. `im.nullstock.mlx-gateway`는 기존 클라이언트의 추론 비활성화 옵션을 MLX 형식으로 변환하며 JSON과 SSE 응답을 전달한다. 두 서비스는 Mac 루프백에 바인딩한다. 런타임 파일과 로그는 `~/.local/share/nullstock`에 있다.

운영 컨테이너의 실제 환경으로 한국어 매수·매도 조건의 기간 20일·60일을 비스트리밍 JSON과 SSE에서 검증했다.

전체 한국어 전략 생성 표본은 3만 토큰 이상을 사용한 MLX 호출을 여러 번 실행했다. 첫 표본은 100초 관측 시간 안에 완료되지 않았고, 초기 복구 호출은 응답 토큰 한도에서 JSON이 잘렸다. 요청의 입력·출력 합계가 초기 32,768토큰 컨텍스트를 넘지 못해 잘리는 동작을 확인하고 MLX 컨텍스트를 65,536토큰으로 조정했다. 전체 전략 해석의 속도와 품질은 짧은 JSON·SSE 연결 검증과 별도로 확인한다.

후속 검증에서 기존 `StrategyIntent` JSON 스키마를 모델에 전달했다. 게이트웨이는 전략 해석 시스템 프롬프트에만 이 스키마를 사용한다. 스키마 파일은 운영 이미지의 Pydantic 계약에서 생성하며, 해당 계약이 바뀌면 함께 다시 생성한다. 운영 스트리밍 경로에서 코스피200, 종가의 20일 이동평균 상향 돌파 매수, 60일 이동평균 하향 돌파 매도를 정확히 확인했다. 콜드 요청은 약 96초가 걸렸고 JSON 복구 호출 없이 해석 검증을 통과했다.
