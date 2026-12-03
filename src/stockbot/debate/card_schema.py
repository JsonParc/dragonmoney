"""C53 card grammar: what a seat says in a card-only debate. No free-text field anywhere.

- play: an event/state card (cards.py vocabulary) with its modifier for THIS stock: sign + / -, power 1~3,
  term short (within the 5-day grading horizon) / mid (beyond it)
- chain: cause -> effect between my own plays (2~4 play ids)
- reply: my relation to another seat's play from the previous round
Bad parts are dropped, never fatal (like debate/schema.py); a body with no valid play is a format failure.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from stockbot.debate.cards import norm_card
from stockbot.debate.schema import DIRECTION_OF, Action, Direction, Team

MAX_PLAYS = 6
MAX_CHAINS = 3
CHAIN_MIN, CHAIN_MAX = 2, 4
MAX_REPLIES = 4
RELS = ("SUPPORT", "REBUT", "CUT_LINK", "DENY_FACT", "PRICED_IN")
NEEDS_CARD = {"REBUT"}


class Play(BaseModel):
    id: str
    card: str
    sign: Literal["+", "-"]
    power: int = Field(ge=1, le=3)
    term: Literal["short", "mid"]


class Reply(BaseModel):
    to: str                      # "<seat_id>.<play_id>" of the previous round
    rel: Literal["SUPPORT", "REBUT", "CUT_LINK", "DENY_FACT", "PRICED_IN"]
    card: str | None = None      # the reason card (required for REBUT)


def _clean_plays(values) -> list[dict]:
    if not isinstance(values, list):
        return []
    out: list[dict] = []
    for i, v in enumerate(values, start=1):
        if not isinstance(v, dict):
            continue
        card = norm_card(v.get("card"))
        sign = v.get("sign")
        term = str(v.get("term", "")).strip().lower()
        try:
            power = min(3, max(1, int(v.get("power"))))
        except (TypeError, ValueError):
            continue
        if not card or sign not in ("+", "-") or term not in ("short", "mid"):
            continue
        pid = v.get("id") if isinstance(v.get("id"), str) and v.get("id").strip() else f"p{i}"
        out.append({"id": pid.strip(), "card": card, "sign": sign, "power": power, "term": term})
    return out[:MAX_PLAYS]


def _clean_replies(values) -> list[dict]:
    if not isinstance(values, list):
        return []
    out: list[dict] = []
    for v in values:
        if not isinstance(v, dict) or not isinstance(v.get("to"), str) or "." not in v["to"]:
            continue
        rel = str(v.get("rel", "")).strip().upper()
        card = norm_card(v.get("card"))
        if rel not in RELS or (rel in NEEDS_CARD and not card):
            continue
        out.append({"to": v["to"].strip(), "rel": rel, "card": card})
    return out[:MAX_REPLIES]


class CardBody(BaseModel):
    """The JSON object a seat returns in a card debate (unknown keys such as 'rationale' are ignored)."""

    action: Action
    confidence: float = Field(ge=0, le=1)
    plays: list[Play] = []
    chains: list[list[str]] = []
    replies: list[Reply] = []

    @field_validator("action", mode="before")
    @classmethod
    def _upper(cls, v):
        return v.strip().upper() if isinstance(v, str) else v

    @field_validator("plays", mode="before")
    @classmethod
    def _plays(cls, v):
        return _clean_plays(v)

    @field_validator("replies", mode="before")
    @classmethod
    def _replies(cls, v):
        return _clean_replies(v)

    @field_validator("chains", mode="before")
    @classmethod
    def _chains_shape(cls, v):
        if not isinstance(v, list):
            return []
        return [[x for x in c if isinstance(x, str)] for c in v if isinstance(c, list)]

    @model_validator(mode="after")
    def _links(self):
        ids = {p.id for p in self.plays}
        self.chains = [c for c in self.chains if CHAIN_MIN <= len(c) <= CHAIN_MAX and set(c) <= ids][:MAX_CHAINS]
        if not self.plays and getattr(self, "valid", True):
            raise ValueError("no valid card play")
        return self


class CardOpinion(CardBody):
    seat_id: str
    team: Team
    round: int
    valid: bool = True
    provider: str | None = None
    model: str | None = None
    output_tokens: int = 0
    fail: Literal["provider", "format"] | None = None  # as Opinion.fail (C49)
    error: str | None = None

    @property
    def direction(self) -> Direction:
        return DIRECTION_OF[self.action]


def prune_replies(op: CardOpinion, prior: list[CardOpinion]) -> CardOpinion:
    """Keep only replies to a play that a valid OTHER seat really made in the previous round."""
    known = {o.seat_id: {p.id for p in o.plays} for o in prior if o.valid and o.seat_id != op.seat_id}
    keep = []
    for r in op.replies:
        seat, _, pid = r.to.partition(".")
        if pid in known.get(seat, set()):
            keep.append(r)
    return op.model_copy(update={"replies": keep})


def compact(op: CardOpinion) -> str:
    """The only form in which seats see each other: codes and numbers, no sentences."""
    if not op.valid:
        return f"{op.seat_id} 기권"
    conf = f"{op.confidence:.2f}"
    conf = conf[1:] if conf.startswith("0") else conf
    parts = [f"{op.seat_id} {op.action.value} {conf}",
             " ".join(f"{p.id} {p.card}{p.sign}{p.power}{p.term[0]}" for p in op.plays)]
    if op.chains:
        parts.append(" ".join(">".join(c) for c in op.chains))
    if op.replies:
        parts.append(" ".join(f"^{r.to}:{r.rel}" + (f"/{r.card}" if r.card else "") for r in op.replies))
    return " | ".join(parts)
