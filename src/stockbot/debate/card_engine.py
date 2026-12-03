"""C53 card-only debate engine.

Same seats, evidence (build_context), quorum and decision rule as DebateEngine; seats answer in cards (card_schema)
and read each other only as compact card lines. The result is a normal DebateResult so the existing trading path
(record_debate, decision_to_intents, grading) handles it unchanged: each Opinion's rationale is the compact card
line (no prose), cards/risks/counters are filled from the plays and replies. The full card rounds and the debate
graph go in result.meta. There is no referee call: the plain-language explanation is made only on request.
"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Callable

from stockbot.config import DebateConfig
from stockbot.debate.card_prompts import card_prompt, card_prompt_version
from stockbot.debate.card_schema import CardBody, CardOpinion, compact, prune_replies
from stockbot.debate.engine import DebateContext, DebateResult, _coerce
from stockbot.debate.schema import Action, CounterCard, Direction, Opinion
from stockbot.debate.seats import Seat
from stockbot.debate.tally import detect_persuasion, direction_vote, resolve_details, team_position
from stockbot.llm.base import LLMError
from stockbot.llm.router import CARD_PREFIX, LLMRouter, complete_json
from stockbot.secrets_filter import redact

log = logging.getLogger(__name__)

_NO_CARD_FORM = {Action.SELL_REBUY: Action.SELL, Action.SWITCH: Action.SELL}


def _abstain(seat: Seat, rnd: int, fail: str, error: str | None, **who) -> CardOpinion:
    return CardOpinion(seat_id=seat.seat_id, team=seat.team, round=rnd, valid=False, action=Action.HOLD,
                       confidence=0.0, plays=[], fail=fail, error=error, **who)


def to_opinion(op: CardOpinion, prior: list[CardOpinion]) -> Opinion:
    """The card opinion in the real debate's shape (no prose: rationale is the compact card line)."""
    want = {Direction.BUY_SIDE: "+", Direction.SELL_SIDE: "-"}.get(op.direction)
    cards = [p.card for p in op.plays if want is None or p.sign == want]
    risks = [p.card for p in op.plays if want is not None and p.sign != want]
    targets = {(o.seat_id, p.id): p.card for o in prior for p in o.plays}
    counters = []
    for r in op.replies:
        seat, _, pid = r.to.partition(".")
        if r.rel == "REBUT" and r.card and (seat, pid) in targets:
            counters.append(CounterCard(target=seat, card=targets[(seat, pid)], counter=r.card).model_dump())
    rationale = compact(op) if op.valid else ("카드 토론 기권: " + (op.error or op.fail or ""))
    return Opinion(seat_id=op.seat_id, team=op.team, round=op.round, valid=op.valid, action=op.action,
                   confidence=op.confidence, rationale=rationale, cards=cards, risks=risks, counters=counters,
                   provider=op.provider, model=op.model, fail=op.fail, error=op.error)


def build_graph(rounds: list[list[CardOpinion]]) -> dict:
    """Nodes: a seat's position per round ("<r>:<seat>") and each card it played ("<r>:<seat>:<play>").
    Edges: plays (position -> card), chain (cause -> effect), reply (position -> the other seat's card of the
    previous round, with the relation and its reason card), carry (the same card played again next round)."""
    nodes, edges = [], []
    for rnd, ops in enumerate(rounds):
        prior = {o.seat_id: o for o in rounds[rnd - 1]} if rnd else {}
        for o in ops:
            if not o.valid:
                continue
            sid = f"{rnd}:{o.seat_id}"
            nodes.append({"id": sid, "kind": "seat", "round": rnd, "seat": o.seat_id, "team": o.team.value,
                          "action": o.action.value, "confidence": o.confidence})
            for p in o.plays:
                nid = f"{sid}:{p.id}"
                nodes.append({"id": nid, "kind": "card", "round": rnd, "seat": o.seat_id, "team": o.team.value,
                              "card": p.card, "sign": p.sign, "power": p.power, "term": p.term})
                edges.append({"src": sid, "dst": nid, "kind": "plays"})
                before = prior.get(o.seat_id)
                same = next((q for q in before.plays if q.card == p.card), None) if before and before.valid else None
                if same is not None:
                    edges.append({"src": f"{rnd - 1}:{o.seat_id}:{same.id}", "dst": nid, "kind": "carry"})
            for c in o.chains:
                edges += [{"src": f"{sid}:{a}", "dst": f"{sid}:{b}", "kind": "chain"} for a, b in zip(c, c[1:])]
            for r in o.replies:
                seat, _, pid = r.to.partition(".")
                e = {"src": sid, "dst": f"{rnd - 1}:{seat}:{pid}", "kind": "reply", "rel": r.rel}
                if r.card:
                    e["card"] = r.card
                edges.append(e)
    return {"nodes": nodes, "edges": edges}


class CardEngine:
    def __init__(self, seats: list[Seat], router: LLMRouter, cfg: DebateConfig,
                 now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 guard: Callable[[], str | None] | None = None, on_ai_out: Callable[[], None] | None = None):
        self.seats = seats
        self.router = router
        self.cfg = cfg
        self.now_fn = now_fn
        self.guard = guard or (lambda: None)          # an abstain reason (free reserve, AI out) or None
        self.on_ai_out = on_ai_out or (lambda: None)  # called when half the seats got no AI answer

    def _ask(self, seat: Seat, ctx: DebateContext, rnd: int, prior: list[CardOpinion]) -> CardOpinion:
        req = card_prompt(seat, ctx, rnd, prior, horizon=self.cfg.grading_horizon_days)
        try:
            body, resp = complete_json(self.router, CARD_PREFIX + seat.seat_id, req, CardBody, self.now_fn())
        except LLMError as e:
            error = redact(f"{type(e).__name__}: {e}")[:600]
            log.warning(f"card {ctx.ticker} r{rnd} {seat.seat_id}: {error}")
            return _abstain(seat, rnd, "provider", error)
        who = {"provider": resp.provider, "model": resp.model, "output_tokens": resp.output_tokens}
        if body is None:
            return _abstain(seat, rnd, "format", redact(f"형식 오류: {resp.text.strip()[:300]}"), **who)
        body = _coerce(body, ctx.holding is not None)
        body = body.model_copy(update={"action": _NO_CARD_FORM.get(body.action, body.action)})
        op = CardOpinion(**body.model_dump(), seat_id=seat.seat_id, team=seat.team, round=rnd, **who)
        return prune_replies(op, prior)

    def _round(self, ctx: DebateContext, rnd: int, prior: list[CardOpinion]) -> tuple[list[CardOpinion], int]:
        reason = self.guard()
        if reason:
            return [_abstain(s, rnd, "provider", reason) for s in self.seats], 0
        with ThreadPoolExecutor(max_workers=len(self.seats)) as pool:
            return list(pool.map(lambda s: self._ask(s, ctx, rnd, prior), self.seats)), len(self.seats)

    def _quorum(self, ops) -> bool:
        valid = [o for o in ops if o.valid]
        return len(valid) >= self.cfg.min_valid_seats and {o.team for o in valid} == {s.team for s in self.seats}

    def run(self, ctx: DebateContext, weights: dict[str, float], max_rounds: int | None = None) -> DebateResult:
        limit = self.cfg.max_rebuttal_rounds if max_rounds is None else max_rounds
        first, calls = self._round(ctx, 0, [])
        if calls and sum(o.fail == "provider" for o in first) * 2 >= len(first):
            self.on_ai_out()
        rounds = [first]
        quorum = self._quorum(first)
        direction, shares = direction_vote(first, weights)
        first_direction = direction if quorum else None
        pos = [team_position(first, weights, t) for t in {s.team for s in self.seats}]
        agreed = quorum and direction is not None and len(set(pos)) == 1 and pos[0] is not None
        if not agreed:
            direction = None
            for rnd in range(1, limit + 1):
                if not quorum:
                    break
                ops, n = self._round(ctx, rnd, rounds[-1])
                rounds.append(ops)
                calls += n
                quorum = self._quorum(ops)
                if not quorum:
                    break
                direction, shares = direction_vote(ops, weights)
                if direction is not None:
                    break
        plain = [[to_opinion(o, rounds[i - 1] if i else []) for o in ops] for i, ops in enumerate(rounds)]
        final = plain[-1]
        return DebateResult(
            ticker=ctx.ticker, as_of=ctx.as_of, kind=ctx.kind, rounds=plain, direction=direction, shares=shares,
            resolved=resolve_details(final, weights, direction) if direction is not None else None,
            deadlock=direction is None and quorum,
            persuasion=detect_persuasion(plain[0], final, direction),
            invalid_seats=sorted({o.seat_id for r in plain for o in r if not o.valid}),
            referee_summary="", held=ctx.holding is not None, first_direction=first_direction,
            meta={"engine": "card", "prompt_version": card_prompt_version(), "debate_config": self.cfg.model_dump(),
                  "weights": dict(weights), "regime": dict(ctx.regime), "regression": dict(ctx.regression),
                  "card_rounds": [[o.model_dump(mode="json") for o in ops] for ops in rounds],
                  "graph": build_graph(rounds), "calls": calls,
                  "output_tokens": sum(o.output_tokens for ops in rounds for o in ops)})
