# WUGA — 명칭 체계와 구현 대응표

> **Big Brain. Small Words.**

작성일: 2026-12-01 · 상태: 연구 프로젝트 명칭 확정. **코드와 패키지 이름은 바꾸지 않는다** (현재 패키지 `stockbot` 유지).

## 1. 명칭

| 명칭 | 풀네임 | 역할 |
|---|---|---|
| **WUGA** | Word-efficient Unified Grammar for Agents | 범용 연구 프레임워크 (에이전트를 위한 언어 효율적 통합 문법 체계) |
| **WUGA-CAVE** | Compositional Argument Vocabulary and Encoding | 논증 어휘와 통신 프로토콜 |
| **WUGA-TRIBE** | Team Reasoning and Interactive Belief Exchange | 멀티 에이전트 토론 엔진 |
| **WUGA-APE** | Adaptive Performance Evaluator | 성과 평가와 가중치 학습 |
| **WUGA-CLUB** | Constraint Layer for Utility and Budget | 위험·예산 제어 (LLM과 독립된 안전 계층) |
| **WUGA-HUNT** | 코드명 (풀네임 미정 — 후보: Heuristic Utility Navigation and Trading) | 첫 번째 금융 응용 시스템 |

- WUGA, CAVE, TRIBE, APE, CLUB은 금융에 묶이지 않는 범용 구성 요소로, HUNT는 그 위의 응용으로 본다.
- 논문·발표에서는 항상 `WUGA-` 접두어를 붙여 기존 연구와 구분한다 (특히 CAVE, APE).

## 2. 현재 코드와의 대응

| 명칭 | 현재 코드 위치 |
|---|---|
| WUGA-CAVE | `src/stockbot/debate/cards.py` (카드 어휘), `debate/schema.py` (cards / counters / risks 필드), `debate/prompts.py` (카드 규칙·목록 주입, 프롬프트 버전 해시) |
| WUGA-TRIBE | `debate/engine.py` (라운드·반박·교착), `debate/seats.py` (8좌석, 4:4), `debate/tally.py` (가중 투표·설득 판정) |
| WUGA-APE | `scoring/scoreboard.py` (방향 점수·비용 차감 점수·여러 기간 수익률·비교군), `signals/regime.py` (장세 꼬리표), `docs/scoring-changelog.md` (채점 방식 이력) |
| WUGA-CLUB | `risk/` (리스크 가드·규칙·`hard_limits.py`), `broker/live_gate.py` (실전 이중 잠금·하루 손실 한도), `llm/budget.py` (AI 비용 상한), `web/auth.py`·`secrets_filter.py` (보안) |
| WUGA-HUNT | `pipeline/` (일일 주기·뉴스 감시), `broker/` (모의·KIS·전환 브로커), `execution/` (승인·주문 실행), `data/` (시세·뉴스·재무), `telegram/`·`web/` (운영) |

## 3. 구현 단계

현재 시스템은 **WUGA의 초기 프로토타입(v0.1)** 이다. 아래 버전 구분은 연구 로드맵이며 코드에 붙은 실제 버전 번호는 아니다.

| 기능 | v0.1 (입대 전) | v0.2 | v0.3 | v1.0 |
|---|---|---|---|---|
| 고정 의미 카드 | O | O | O | O |
| 자연어 보완 (rationale) | O | O | O | O |
| 멀티 에이전트 토론 | O | O | O | O |
| 성과 기반 가중치 | O | O | O | O |
| 조합형 논증 문법 (REBUT / DENY / UNDERCUT 등) | — | O | O | O |
| 적응형 압축 (카드 / 조합 / 자연어 선택) | — | — | O | O |
| 요청 기반 정보 복원 (EXPAND) | — | — | O | O |
| 카드 체계 개선 (복합 카드·병합·제거, 텔레그램 승인) | — | — | — | O |
| 금융 외 범용성 검증 | — | — | — | O |

- v0.1 다음 작업은 휴가 때 진행할 수 있다. 그 재료가 되도록 입대 전에 "카드로 표현하지 못한 근거"와 "의견별 토큰 사용량"을 기록한다.

## 4. 후속 연구 아이디어: Wug Test와의 연결

Wug Test (Berko, 1958)는 처음 보는 단어(예: wug)에도 이미 익힌 문법 규칙을 적용할 수 있는지 보는 언어학 실험이다.

| Wug Test | WUGA |
|---|---|
| 새로운 단어 | 새로운 사건 |
| 기존 문법 규칙 | 기존 카드와 조합 규칙 |
| 언어적 일반화 | 조합적 일반화 |
| 사람의 언어 능력 평가 | AI의 논증 표현 능력 평가 |

후보: **WUGA Generalization Test** — 기존 카드와 문법만으로 처음 보는 상황을 얼마나 정확하게 표현하는지 평가하는 자체 벤치마크. 금융 수익률은 시장 잡음이 커서 통신 손실과 구분이 어렵기 때문에, 정답이 정해진 과제로 따로 평가한다.

## 5. 선행 연구·명칭 중복 (2026-12-01, GPT 검색 결과 — 직접 재확인 안 함)

| 약칭 | 기존 사례 | 비고 |
|---|---|---|
| CAVE | CaveAgents (github.com/sanad-source/cave-agents) | **멀티 에이전트 토큰 사용량 최적화 — 연구 목적이 겹친다.** 논문에서 관련 연구로 인용하고 차이(적응형 압축, 성과 기반 카드 진화)를 밝힐 것 |
| TRIBE | Tribe (github.com/StreetLamb/tribe) | 멀티 에이전트 팀 협업 프레임워크 |
| APE | Automatic Prompt Engineer (Zhou et al., arXiv 2211.01910) | 같은 LLM 분야의 유명 연구 — 반드시 `WUGA-APE`로 표기 |
| CLUB | Cluster of Bandits (Gentile et al., ICML 2014) | 머신러닝 알고리즘 |
| HUNT | Hunt (huntcompute.ai) | AI 에이전트 실행·관리 도구 |
| WUGA | 같은 분야 사례 없음 | PyPI `wuga` 미등록으로 보임 (404). 상표 조사는 안 함 |

- 그 밖의 비교 대상: TradingAgents (Tauric Research, arXiv 2412.20138) — 분석은 구조화 보고서, 토론은 자연어. 설계 요약 문서 8장 참고.

## 6. 하지 않기로 한 것

- 지금 패키지 이름을 바꾸거나 `wuga` 패키지로 리팩터링하지 않는다. 12/14 기능 동결 전 안정화가 우선이다.
- PyPI 이름을 빈 패키지로 선점하지 않는다. PyPI 규정(PEP 541)이 이름만 차지하는 패키지를 금지한다. 실제 기능·README·라이선스를 갖춘 첫 버전을 만들 때 등록한다.
