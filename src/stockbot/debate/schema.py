from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from stockbot.debate.cards import MAX_CARDS, MAX_COUNTERS, MAX_RISKS, clean_cards, norm_card


class Team(StrEnum):
    CHART = "chart"
    NEWS = "news"


class Action(StrEnum):
    BUY = "BUY"
    ADD = "ADD"
    HOLD = "HOLD"
    TRIM = "TRIM"
    SELL = "SELL"
    SELL_REBUY = "SELL_REBUY"
    SWITCH = "SWITCH"


class Direction(StrEnum):
    BUY_SIDE = "buy_side"
    HOLD = "hold"
    SELL_SIDE = "sell_side"


DIRECTION_OF: dict[Action, Direction] = {
    Action.BUY: Direction.BUY_SIDE,
    Action.ADD: Direction.BUY_SIDE,
    Action.HOLD: Direction.HOLD,
    Action.TRIM: Direction.SELL_SIDE,
    Action.SELL: Direction.SELL_SIDE,
    Action.SELL_REBUY: Direction.SELL_SIDE,
    Action.SWITCH: Direction.SELL_SIDE,
}


class CounterCard(BaseModel):
    """A rebuttal: which seat's card is being answered, and with which card."""

    target: str
    card: str
    counter: str


def _clean_counters(values) -> list[dict]:
    if not isinstance(values, list):
        return []
    out = []
    for v in values:
        if not isinstance(v, dict) or not isinstance(v.get("target"), str):
            continue
        card, counter = norm_card(v.get("card")), norm_card(v.get("counter"))
        if card and counter:
            out.append({"target": v["target"].strip(), "card": card, "counter": counter})
    return out[:MAX_COUNTERS]


class OpinionBody(BaseModel):
    """The JSON object every seat must return."""

    action: Action
    confidence: float = Field(ge=0, le=1)
    size_pct: float | None = Field(default=None, ge=0, le=1)
    target_price: float | None = None
    rebuy_price: float | None = None
    expected_drop_pct: float | None = None
    horizon_days: int = 5
    switch_to: str | None = None
    rationale: str
    evidence: list[str] = []
    cards: list[str] = []              # evidence cards (debate/cards.py vocabulary)
    counters: list[CounterCard] = []   # rebuttals of other seats' cards
    risks: list[str] = []              # biggest risks to this seat's own view, as cards

    @field_validator("action", mode="before")
    @classmethod
    def _upper(cls, v):
        return v.strip().upper() if isinstance(v, str) else v

    # bad or unknown cards are dropped, never fatal: the opinion itself stays valid
    @field_validator("cards", mode="before")
    @classmethod
    def _cards(cls, v):
        return clean_cards(v, MAX_CARDS)

    @field_validator("risks", mode="before")
    @classmethod
    def _risks(cls, v):
        return clean_cards(v, MAX_RISKS)

    @field_validator("counters", mode="before")
    @classmethod
    def _counters(cls, v):
        return _clean_counters(v)


class Opinion(OpinionBody):
    seat_id: str
    team: Team
    round: int
    valid: bool = True
    provider: str | None = None   # which provider/model actually answered (model drift tracking)
    model: str | None = None
    llm_meta: dict = {}
    # C49, only when valid is False: "provider" = no AI could answer (rate limit, quota, outage, cost lock; not the
    # seat's fault, no penalty), "format" = an AI answered but not in the required form. error: the short reason.
    fail: Literal["provider", "format"] | None = None
    error: str | None = None

    @property
    def direction(self) -> Direction:
        return DIRECTION_OF[self.action]


class ResolvedAction(BaseModel):
    action: Action
    size_pct: float | None = None
    target_price: float | None = None
    rebuy_price: float | None = None
    switch_to: str | None = None


class PersuasionRecord(BaseModel):
    persuading_team: Team | None = None
    switched_seats: list[str] = []
