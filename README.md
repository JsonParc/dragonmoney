# dragonmoney — 여러 AI가 토론해서 매매하는 미국 주식 봇

차트팀 AI 4명과 뉴스팀 AI 4명이 종목마다 토론하고, 가중 투표·판정 결과를 코드 기반 위험 관리와 주문 승인 절차에 넘깁니다.
보유 종목 관련 뉴스는 여러 매체끼리 대조해서 확인된 뉴스에만 반응하고, 텔레그램과 휴대폰용 관리페이지로 보고·승인·제어합니다.

> ⚠️ 투자 손실 책임은 사용하는 사람에게 있습니다. 기본은 **모의투자**입니다. 실전(한국투자증권) 연결은
> 이중 잠금으로 꺼져 있고, 켜는 방법은 아래 [실전 연결 (한국투자증권 KIS)](#실전-연결-한국투자증권-kis)에 있습니다.

## 현재 개발 상태 (2026-12-01)

연구 명칭은 **WUGA**, 주식 응용 코드명은 **WUGA-HUNT**입니다. 저장소명 `dragonmoney`와 Python 패키지 `stockbot`은 유지합니다.

- **결함 수정 브랜치:** `fix/kis-review-recovery` (자동 테스트 657개 통과, 3개 제외). 기존 구현은 [`feat/scoring-cards-backup`](https://github.com/JsonParc/dragonmoney/tree/feat/scoring-cards-backup)에 보존합니다. 수정 내용과 복구 기준은 [명령 기록 §7.5](docs/user-commands.md)를 확인하세요.
- **`main`:** 기존 정적 사이트 기준 코드를 유지하고 최신 안내·설계 문서를 반영합니다. 최신 KIS 코드는 아직 병합하지 않았습니다.
- **KIS 1~8단계:** 구현과 단계별 검토 완료. 전체 검토 기준 코드 `d4d953f`에서 테스트 632개 통과가 보고됐습니다. 실제 KIS 모의서버·실계좌 검증을 대신하는 결과는 아닙니다.
- **전체 검토 후 수정:** 주문 복구(C1), 긴급정지 저장·설정 경합(I3·M5), 장기 무수신(I4), 환경변수 오타(I5), 장 마감 재시도(I7), 로그·알림 가림(M3·M4)을 보강했습니다. 실전 전 필수였던 고점 대비 손실 기준(I1)과 KIS 일시 오류 처리(I2)도 고쳤습니다. 실제 KIS 응답 검증(I6), 모의서버·실계좌 확인, 독립 재검토가 남아 **무인 운영은 보류**합니다.
- **실제 운영:** KIS 모의서버 확인, 실계좌 1주 왕복, 연속 모의 운영, 백업 복구 확인은 아직 완료되지 않았습니다. 아래 실전 절차는 결함 수정·검증 후 사용할 안내입니다.
- **AI 비용 통제:** 하루 5,000원·월 160,000원은 확정된 목표 한도이며 **아직 구현되지 않았습니다**. 현재 USD 비용 관리만으로 이 원화 한도가 보장되지는 않습니다.
- 이번 GitHub 업데이트는 소스·문서 보관입니다. 유료 서버 생성이나 실전 거래 활성화를 의미하지 않습니다.

명령과 진행 상황은 [사용자 명령 기록](docs/user-commands.md), 명칭은 [WUGA 대응표](docs/wuga-naming.md), 채점 이력은 [변경 기록](docs/scoring-changelog.md), 비용 설계는 [계획서](docs/superpowers/specs/2026-12-01-llm-cost-control-plan.md)를 참고하세요.

`feat/regression-evidence`에는 차트팀과 거시경제 담당이 참고하는 회귀분석 도구를 추가했습니다.
저장된 최근 60개 종가의 추세와 60개 일수익률의 SPY 민감도를 Python으로 계산해 토론 입력·기록에 넣습니다.
표본 내 설명력은 미래 예측 정확도가 아니며, 데이터가 부족하면 분석 불가로 표시합니다. 추가 투표 좌석이나 직접 주문 신호는 없습니다.

## 내 PC에서 실행 (Windows)

1. Python 3.11+ 와 Node.js 20+ 설치
2. `.env.example` 을 복사해 `.env` 를 만들고 값을 채웁니다 (최소: `STOCKBOT_WEB_PASSWORD`, `STOCKBOT_PIN`, `STOCKBOT_SECRET_KEY`)
3. `start.bat` 실행 → 브라우저에서 http://127.0.0.1:8000
   - 키 없이 화면만 보기: `start.bat --demo` (비밀번호 `demo`)
   - 오늘·내일 스케줄 확인: `start.bat --dry-run`

## Render 배포

### 정적 사이트로 (무료, 지금 테스트용)
봇은 돌지 않고, **학습 파일을 읽기 전용으로 보여주는 화면**만 올라갑니다.
1. Render → **New → Static Site** → 이 저장소
2. Build Command: `cd web-ui && npm ci && npm run build` / Publish Directory: `web-ui/dist`
3. 기본으로 `web-ui/public/stockbot-state.json`(데모 데이터)을 보여줍니다. 내 PC에서 학습한 결과를 올리려면:
   `start.bat --export web-ui\public\stockbot-state.json` → 커밋·푸시 → 자동 재배포
   (화면의 **학습 파일 열기**로 올리지 않고 내 폰에서만 열어볼 수도 있습니다)
- 이 파일은 공개 주소로 누구나 볼 수 있습니다. 실제 계좌가 생기면 올리지 마세요.

### 동적 사이트로 (Starter 요금제 + 영구 디스크)
`render.yaml`은 Starter 플랜(월 $7, 잠들지 않음)과 2GB 영구 디스크(`/app/data`, 월 약 $0.5)를 씁니다.
DB가 재시작·재배포 후에도 남습니다.
같은 코드가 서버를 감지하면 자동으로 실제 봇 화면(로그인·승인·설정·텔레그램)으로 동작합니다.

1. Render 대시보드 → **New → Blueprint** → 이 저장소 선택 (`render.yaml` 사용, Docker 웹 서비스)
2. 환경변수 입력: `STOCKBOT_WEB_PASSWORD`, `STOCKBOT_PIN`, 텔레그램 토큰·chat id, Finnhub·Gemini·Groq 키
   (KIS 키와 하드 리밋은 비워 둬도 됩니다 — 아래 "실전 연결" 참고)
3. 배포 후 `https://<서비스이름>.onrender.com` 접속

### 텔레그램 봇
SLBM 위키 밸런스 패치 봇과 **같은 봇 토큰**을 씁니다. 위키는 채널에 패치 소식을 보내고, 주식 봇은 개인 채팅에서 명령을 받습니다.
1. `STOCKBOT_TELEGRAM_TOKEN` 에 위키의 `BALANCE_TELEGRAM_BOT_TOKEN` 값을 넣고 배포
2. 텔레그램에서 그 봇과 1:1 대화를 열고 `/id` → 나온 숫자를 `STOCKBOT_TELEGRAM_CHAT_IDS` 에 `[숫자]` 로 넣고 재배포
3. 이후 `/status`, `/pending` 등 명령 사용 (명령어 메뉴는 시작할 때 자동 등록)
- 주식 봇이 켜져 있는 동안에는 위키 관리 화면의 "채널 ID 찾기"가 동작하지 않을 수 있습니다(같은 봇의 업데이트를 주식 봇이 받아가기 때문). 채널 ID는 이미 설정돼 있으면 문제없습니다.

### 무료 플랜으로 돌릴 경우 주의
- **15분 동안 접속이 없으면 서버가 잠듭니다.** 잠들면 스케줄러와 텔레그램도 멈춥니다. 외부 모니터링(예: UptimeRobot)으로 `/healthz` 를 5분마다 호출하면 깨어 있게 할 수 있습니다.
- **디스크가 유지되지 않습니다.** 재시작·재배포 때마다 DB(모의 계좌, 토론 기록, 점수판)가 초기화됩니다. 장기 운영은 영구 디스크가 있는 유료 플랜이나 외부 DB가 필요합니다.
- 메모리 512MB라 FinBERT(선택 기능)는 쓰지 않고 키워드 기반 뉴스 판정을 씁니다.

## 백업 (구글 드라이브)
매주 일요일 04:00(KST)에 DB 스냅샷을 내 구글 드라이브 `dragonmoney-backups` 폴더에 올리고, 최근 8개만 남깁니다.
같은 시각 텔레그램으로 주간 수익률 요약을 보냅니다. 드라이브를 설정하지 않으면 텔레그램으로 파일을 보냅니다(45MB까지).
- 스냅샷에는 LLM 응답 캐시가 빠집니다. 키·PIN·비밀번호는 원래 DB에 없습니다(환경변수에만 있음).
- DB가 800MB를 넘으면 180일 지난 뉴스를 드라이브에 따로 보관(`archive-news-*.jsonl.gz`)한 **뒤에만** 서버에서 지웁니다.
  토론·채점·주문 기록은 지우지 않습니다.
- 텔레그램: `/backup` 지금 백업, `/backupstatus` 마지막 백업·DB 크기 확인. 실패하면 텔레그램으로 알림이 옵니다.

### 처음 한 번 설정 (PC에서 약 10분)
1. https://console.cloud.google.com → 새 프로젝트 만들기
2. **API 및 서비스 → 라이브러리 → Google Drive API → 사용**
3. **OAuth 동의 화면**: 사용자 유형 "외부" → 앱 이름·이메일 입력 → 테스트 사용자에 내 구글 계정 추가
4. **게시 상태를 "프로덕션"으로 바꾸기 (앱 게시)** — "테스트" 상태로 두면 토큰이 7일 뒤 만료돼 백업이 조용히 멈춥니다.
   이 봇은 `drive.file`(봇이 만든 파일만 접근) 권한만 씁니다. 로그인 때 "확인되지 않은 앱" 경고가 나오면 고급 → 이동.
5. **사용자 인증 정보 → 사용자 인증 정보 만들기 → OAuth 클라이언트 ID → 데스크톱 앱** → 클라이언트 ID·보안 비밀번호 복사
6. `.env`에 `STOCKBOT_GDRIVE_CLIENT_ID`, `STOCKBOT_GDRIVE_CLIENT_SECRET` 입력 → `start.bat --drive-auth` →
   브라우저에서 허용 → 터미널에 나온 `STOCKBOT_GDRIVE_REFRESH_TOKEN` 복사
7. Render 환경변수에 세 값 입력 → 재배포 → 텔레그램 `/backup` 으로 확인 → 드라이브에 파일이 생겼는지 확인
- refresh token은 비밀번호처럼 다루세요. 유출되면 구글 계정 → 보안 → 서드파티 앱 액세스에서 이 앱을 삭제하면 바로 무효가 됩니다.

### 복구
1. 드라이브에서 `snapshot-....db.gz` 내려받기 → 압축 풀기 → PC의 `data/stockbot.db` 자리에 두기
2. `start.bat --export state.json` → 서버 관리페이지 설정 → **불러오기** (PIN)

## 실전 연결 (한국투자증권 KIS)

실제 돈으로 주문이 나가려면 **모두** 참이어야 합니다: ① 환경변수 `STOCKBOT_LIVE_TRADING_ENABLED=true`
② `/mode real` (PIN) ③ 24시간 안의 연결 테스트 통과 (`/kischeck`) ④ 이 실행이 켜진 뒤 계좌 동기화 성공
⑤ 매수는 일시정지·긴급 정지가 아닐 때만 ⑥ 하드 리밋 3개가 모두 설정됨. 하나라도 빠지면 주문을 보내지 않습니다.
`/status` 아래쪽에 지금 막힌 이유가 전부 나옵니다.

### 준비 (사람이 할 일)
1. **자동매매 전용 소액 계좌**를 한국투자증권에 새로 만듭니다 (생활비·기존 투자 계좌와 분리). 신용·미수 거래는 끕니다.
2. 앱에서 **해외주식 거래 신청**, 테스트용 소액 **달러 환전**.
3. [KIS Developers](https://apiportal.koreainvestment.com)에서 **API 신청 — 실전과 모의투자 둘 다**. 앱키·앱시크릿과 계좌번호(8자리-2자리)를 받습니다.
   발급 화면에서 앱키 유효기간·갱신 조건을 확인해 두세요.
4. Render, GitHub, 구글, 텔레그램 계정에 **2단계 인증**을 켭니다 (이 계정들이 곧 계좌 열쇠입니다).

### 환경변수 (모의·실전 완전 분리)
| 변수 | 뜻 |
|---|---|
| `STOCKBOT_KIS_MOCK_APP_KEY` / `_APP_SECRET` / `_ACCOUNT` | 모의투자 키 (PC 테스트용) |
| `STOCKBOT_KIS_LIVE_APP_KEY` / `_APP_SECRET` / `_ACCOUNT` | 실계좌 키 |
| `STOCKBOT_LIVE_TRADING_ENABLED` | 실전 잠금 1. 기본 `false` |
| `STOCKBOT_LIVE_MAX_ORDER_USD` | 주문 1건 상한 (입대 전 테스트 값 `100`) |
| `STOCKBOT_LIVE_MAX_DAILY_BUY_USD` | 하루 매수 합계 상한 (`200`) |
| `STOCKBOT_LIVE_MAX_DAILY_LOSS_USD` | 하루 손실 상한, 넘으면 신규 매수 정지 + 알림 (`30`) |
- 하드 리밋은 환경변수에서만 읽습니다. 웹·텔레그램으로는 올릴 수 없고, 값이 없으면 실전 주문을 거부합니다.
- 빈 값(`KEY=`)은 설정 안 한 것으로 봅니다.
- **실전 키와 `STOCKBOT_LIVE_TRADING_ENABLED=true`는 한 곳(서버 하나)에만 둡니다.** PC와 서버가 동시에 실전이면 안 됩니다:
  실전 주문 잠금(lease)과 하루 한도는 DB마다 따로라서, 두 곳이 같은 계좌로 각각 한도만큼 주문할 수 있습니다.

### 알림톡 (토큰 발급 알림)
KIS 접근 토큰을 새로 받을 때마다 카카오톡 알림이 옵니다. 봇은 토큰을 메모리에만 두고 만료 전까지 다시 쓰므로
**하루 1번 정도가 정상**입니다 (재시작하면 새로 받음). **갑자기 자주 오면 이상 신호**입니다 — 다른 곳에서 키를 쓰고 있을 수 있으니
KIS Developers에서 키를 재발급하고 Render 환경변수를 바꾸세요.

### 입대 전 테스트 순서 (PC에서)
1. 모의투자: `.env`에 모의 키 3개 + 하드 리밋 3개 → `start.bat --kis-check` → 미국 장중에 `start.bat --kis-roundtrip AAPL`
   (`--kis-env` 기본값이 `mock`). 1주 매수 → 체결 확인 → **체결된 수량만** 매도합니다. 10분 안에 체결 안 되면 취소하고 매도하지 않습니다.
2. 실계좌: `.env`에 실전 키 3개, `STOCKBOT_LIVE_TRADING_ENABLED=true` → `start.bat --kis-check --kis-env live` →
   PC에서 봇을 띄워 관리페이지 설정에서 브로커를 실전으로 (PIN; 서버가 같은 텔레그램 봇을 쓰고 있으면 텔레그램 대신 관리페이지로) →
   봇을 끄고 미국 장중에 `start.bat --kis-roundtrip <저가 종목> --kis-env live`.
   봇이 정상 종료되지 않았다면(창을 강제로 닫음, 정전 등) 실전 주문 잠금이 남아 있으니 **최대 10분 기다린 뒤** 실행하세요
   (그 전에는 "다른 인스턴스가 실전 주문 중"으로 거부되고 아무것도 보내지 않습니다).
   실전 왕복은 봇과 똑같이 계좌 동기화 → 실전 잠금 → 하드 리밋을 거칩니다. 잠금이 닫혀 있으면 이유를 출력하고 아무것도 보내지 않습니다.
   KIS 앱에 체결 2건이 보이면 성공.
3. 테스트가 끝나면 PC `.env`에서 실전 키와 `STOCKBOT_LIVE_TRADING_ENABLED`를 지우고, `/mode paper`로 돌려놓습니다.
   서버는 모의 + 자동으로 둔 채 입대합니다.

### 휴대폰으로 실전 켜기 (서버)
1. **먼저 자동 배포를 끕니다**: `render.yaml`의 `autoDeployTrigger: commit` → `off` (또는 Render 대시보드 → Settings → Auto-Deploy 끔).
   실계좌를 쓰는 동안에는 배포를 대시보드에서 직접 합니다 (커밋 하나로 실전 봇이 재시작되지 않게).
2. Render 대시보드 → Environment에 실전 키 3개와 하드 리밋 3개, `STOCKBOT_LIVE_TRADING_ENABLED=true` → 저장 (서비스가 재시작됨)
3. 텔레그램 `/kischeck` → "통과" 확인 → `/mode real` (PIN) → 계좌 동기화 결과가 답으로 옵니다
4. `/status`의 "실전 주문 잠금: 열림" 확인

### 운영 중
- **한도 올리기**: Render → Environment에서 `STOCKBOT_LIVE_MAX_*` 3개를 바꾸고 저장 (휴대폰 가능, 서비스 재시작).
- **하루 손실 한도**는 계좌 전체 평가금액(달러 현금 + 보유 주식)으로 잽니다. 내가 앱에서 직접 산 주식의 등락, 입금·출금도 포함됩니다.
  그날 첫 동기화 때 값이 기준입니다.
- **고점 대비 손실(서킷브레이커, 기본 -20%)** 은 실전에서 계좌 현금이 아니라 **봇 자신의 돈**(투입금 한도 + 봇 매매의 실현·평가 손익)으로 잽니다.
  입금·출금·달러 이동·앱에서 직접 산 주식으로는 걸리지 않습니다. 걸려서 매수가 멈췄고 계속하려면 `/resetpeak` (PIN, 지금 금액을 새 고점으로) → `/resume` (PIN).
- **KIS 일시 오류**(서버 오류 화면, 응답 지연, 호출 한도, 토큰 서버 장애)는 조회를 잠깐 재시도하고, 그래도 연속 3회 나거나 계좌 동기화가 일시 오류로 실패하면
  신규 실전 매수만 막습니다. **다음 계좌 동기화가 성공하면 자동으로 풀립니다 (PIN 불필요)**, 매도·손절은 계속합니다. `/status`에 표시됩니다.
  인증 오류·응답 형식 변경은 지금처럼 `/resume` (PIN)이 필요합니다.
- `/stop` 긴급 정지 (PIN 없음): 토론·AI 호출·매수·일반 매도를 멈춥니다. **강제 손절은 계속** 동작합니다. `/liquidate`(PIN)는 정지 중에도 됩니다.
  `/pause`는 신규 매수만 멈춥니다. 둘 다 `/resume`(PIN)으로 풉니다.
- `/orders`: 봇이 스스로 결론을 못 낸 주문(응답 유실, 체결 조회에 안 보임 등) 목록. 그 종목은 정리될 때까지 새 주문이 막힙니다.
  KIS 앱에서 확인한 뒤 `/resolve 번호 cancelled` (체결 안 됨) 또는 `/resolve 번호 filled 수량 가격` (PIN).
  웹 API `POST /api/orders/{번호}/resolve`도 같습니다 (로그인 + PIN). 정리는 봇의 기록만 바꾸고 KIS에는 아무것도 보내지 않습니다.
- `/resetloss` (PIN): "하루 손실 기준값을 읽을 수 없어" 알림이 오면, 기준값과 손실 알림 기록을 지워 다음 점검 때 그 시점 평가금액으로 다시 잡습니다.
  **실제로 하루 손실 한도를 넘은 경우는 풀 수 없습니다** (다음 장에 초기화, 한도 변경은 Render 환경변수로만).
  일시정지는 풀지 않습니다 (`/resume` 따로).
- 강제 손절이 결정되면(평단, 현재가, 손실률, 기준) 한 번, 체결·일부 체결·거절·만료되면 한 번 텔레그램으로 알립니다.
- `/kischeck` 통과 기록은 24시간 유효합니다. 실전 중에는 매일 장 시작 30분 전 계좌 동기화가 같은 점검을 다시 해서 기록을 갱신합니다.
  동기화가 실패하면 실전 주문이 멈추고 알림이 옵니다 — 일시 오류면 몇 분 뒤 스스로 다시 동기화하고, 그 밖의 원인이면 확인한 뒤 `/kischeck`, `/resume` (PIN).
- **최후 수단**: Render 대시보드 → 서비스 → **Suspend** (휴대폰 가능). 봇이 완전히 멈춥니다.
  `/mode paper`도 실전 주문을 끊지만, 그러면 **실계좌 보유 종목은 봇이 더는 관리하지 않습니다 (손절 포함)**.

### 텔레그램 명령어
`/status` 상태(실전 잠금 이유 포함) · `/kischeck` KIS 연결 점검 · `/orders` 처리 안 된 KIS 주문 ·
`/resolve 번호 cancelled|filled 수량 가격` 주문 정리 (PIN) · `/resetloss` 하루 손실 기준 초기화 (PIN) · `/resetpeak` 고점 대비 손실 기준 초기화 (PIN) ·
`/mode paper|real` (PIN) · `/pause` · `/stop` · `/resume` (PIN) · `/liquidate` (PIN) — 전체 목록은 `/help`.

## 학습 파일 (내보내기 · 불러오기)
- 내보내기: `start.bat --export 파일.json` (LLM 응답 캐시까지: `--with-cache`) / 동적 사이트 설정 화면의 **내보내기**
- 불러오기: `start.bat --import 파일.json` / 동적 사이트 설정 화면의 **불러오기** (PIN 필요, 현재 기록을 덮어씀)
- 담기는 것: 설정, 좌석 점수·가중치, 토론 기록, 모의 계좌, 자산 추이. 키·PIN·비밀번호는 절대 담기지 않습니다.

## 개발

```
python -m venv .venv && .venv\Scripts\pip install -r requirements.lock && .venv\Scripts\pip install -e .[dev]
.venv\Scripts\python -m pytest -q
cd web-ui && npm install && npm run build
```

설계 문서: `docs/superpowers/specs/`, 구현 계획: `docs/superpowers/plans/`
