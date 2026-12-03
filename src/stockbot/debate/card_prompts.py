"""C53 card debate prompts: the same evidence as the real debate, but seats answer and read cards only."""
from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

from stockbot.debate.card_schema import MAX_CHAINS, MAX_PLAYS, MAX_REPLIES, CardOpinion, compact
from stockbot.debate.cards import vocabulary_text
from stockbot.debate.prompts import SEAT_MAX_TOKENS, evidence_lines, finish_request
from stockbot.debate.schema import Team
from stockbot.debate.seats import Seat
from stockbot.llm.base import LLMRequest

if TYPE_CHECKING:
    from stockbot.debate.engine import DebateContext

# SELL_REBUY / SWITCH need a price or another ticker, which cards cannot say: the card bot does without them
CARD_HELD_ACTIONS = "ADD, HOLD, TRIM, SELL"
CARD_NEW_ACTIONS = "BUY, HOLD"

_SCHEMA = json.dumps({
    "action": "행동", "confidence": "number 0~1",
    "plays": [{"id": "p1", "card": "카드 코드", "sign": "+|-", "power": "1|2|3", "term": "short|mid"}],
    "chains": [["p1", "p2"]],
    "replies": [{"to": "좌석ID.p1", "rel": "SUPPORT|REBUT|CUT_LINK|DENY_FACT|PRICED_IN", "card": "카드 코드 또는 null"}],
}, ensure_ascii=False)

_CARD_RULES = """규칙 (카드 토론):
- 이 토론은 카드로만 한다. 문장(설명·이유·요약)은 쓰지 않는다. 다른 좌석도 너의 카드만 본다.
- 반드시 아래 행동 중 하나를 고른다. 허용 행동: {allowed}
- 판단 기준 기간: 지금부터 {horizon}거래일 뒤의 가격으로 채점된다.
- plays: 판단 근거 카드 1~{max_plays}장. 각 카드마다
  sign: 이 종목 가격에 + (오르게 함) / - (내리게 함),
  power: 1 약함 / 2 보통 / 3 강함,
  term: short ({horizon}거래일 안에 작용) / mid (그 이후에 작용).
  내 판단이 틀릴 수 있는 위험도 반대 방향 sign의 카드로 넣는다. id는 p1, p2 … 순서.
- chains: 내 카드끼리 원인 → 결과 순서 (예 ["p1","p2"] = p1 때문에 p2). 한 사슬 2~4장, 최대 {max_chains}개.
- replies: 반박 라운드에서만. 직전 라운드 다른 좌석 카드에 대한 관계, 최대 {max_replies}개.
  SUPPORT 지지 / REBUT 반박 (card에 반박 근거 카드 필수) / CUT_LINK 그 연결은 성립 안 함 /
  DENY_FACT 그 사건은 사실이 아님 / PRICED_IN 이미 가격에 반영됨.
- 다른 좌석의 카드가 더 설득력 있으면 입장을 바꿔도 된다.
- 출력은 JSON 객체 하나만. 스키마:
{schema}"""


def card_system(seat: Seat, held: bool, horizon: int) -> str:
    rules = _CARD_RULES.format(allowed=CARD_HELD_ACTIONS if held else CARD_NEW_ACTIONS, horizon=horizon,
                               max_plays=MAX_PLAYS, max_chains=MAX_CHAINS, max_replies=MAX_REPLIES, schema=_SCHEMA)
    return (f"너는 미국 주식 매매 토론에 참여한 {'차트팀' if seat.team == Team.CHART else '뉴스팀'}의 "
            f"'{seat.role_ko}'다.\n{seat.persona}\n\n{rules}\n\n카드 목록:\n{vocabulary_text()}")


def card_prompt(seat: Seat, ctx: "DebateContext", rnd: int, prior: list[CardOpinion], horizon: int = 5) -> LLMRequest:
    lines = evidence_lines(seat, ctx)
    if rnd >= 1 and prior:
        lines.append(f"\n[직전 라운드 카드 — 반박 라운드 {rnd}] (형식: 좌석 행동 확신 | id 카드 부호 세기 기간(s/m) | "
                     "사슬 | ^응답)")
        for o in prior:
            lines.append(f"- {'차트팀' if o.team == Team.CHART else '뉴스팀'} {compact(o)}")
        lines.append("다른 좌석 카드에 replies로 응답하고, 최종 카드를 JSON으로 다시 제출하라.")
    return finish_request(seat, ctx, card_system(seat, ctx.holding is not None, horizon), lines, SEAT_MAX_TOKENS)


def card_prompt_version() -> str:
    from stockbot.debate.seats import DEFAULT_SEATS

    parts = [_CARD_RULES, _SCHEMA, CARD_HELD_ACTIONS, CARD_NEW_ACTIONS, vocabulary_text()]
    parts += [f"{s.seat_id}|{s.role_ko}|{s.persona}" for s in DEFAULT_SEATS]
    return "card-" + hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:12]
