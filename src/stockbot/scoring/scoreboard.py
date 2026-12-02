"""Outcome-verified scoreboard: seats earn points only when the market proves them right (spec §7.6)."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timezone
from typing import Callable, Literal

from sqlalchemy import select

from stockbot.config import DebateConfig
from stockbot.debate.engine import DebateResult
from stockbot.debate.schema import DIRECTION_OF, Direction
from stockbot.debate.tally import direction_vote
from stockbot.market_calendar import add_trading_days, trading_days_between
from stockbot.models import DebateGradeRow, DecisionRow, ScoreEvent, SeatScore

Outcome = Literal["correct", "wrong", "neutral"]
SCORING_VERSION = "v3"  # history: docs/scoring-changelog.md
HORIZONS = (1, 3, 5, 10, 20)
BENCHMARK = "SPY"


def grade(direction: Direction, ret: float, cfg: DebateConfig) -> Outcome:
    if direction == Direction.BUY_SIDE:
        return "correct" if ret > cfg.neutral_threshold else "wrong" if ret < -cfg.neutral_threshold else "neutral"
    if direction == Direction.SELL_SIDE:
        return "correct" if ret < -cfg.neutral_threshold else "wrong" if ret > cfg.neutral_threshold else "neutral"
    return "correct" if abs(ret) <= cfg.hold_band else "wrong"


def points(direction: Direction, ret: float, cfg: DebateConfig) -> float:
    """Individual points for one call, scaled by how big the move was (a 0.5% hit is not worth a 20% hit).

    BUY/SELL side: |ret| / magnitude_ref, capped. HOLD correct: a fixed hold_band / magnitude_ref
    (sitting out a flat market is worth about as much as catching a hold_band-sized move).
    HOLD wrong: penalised by the size of the move it sat out."""
    outcome = grade(direction, ret, cfg)
    if outcome == "neutral":
        return 0.0
    if direction == Direction.HOLD and outcome == "correct":
        size = cfg.hold_band / cfg.magnitude_ref
    else:
        size = min(cfg.magnitude_cap, abs(ret) / cfg.magnitude_ref)
    return round(cfg.individual_point * size * (1 if outcome == "correct" else -1), 4)


def net_edge(direction: Direction, held: bool, ret: float, cfg: DebateConfig) -> float:
    """What following this call earns over the horizon after trading costs, versus doing nothing.

    Costs depend on the action and the position: a buy pays a round trip (in now, out later); selling a
    held position pays one sale and avoids the move; holding, or "selling" what is not held, trades nothing.
    Recorded next to the directional points for analysis; it does not move seat weights."""
    c = cfg.cost_one_way
    if direction == Direction.BUY_SIDE:
        return ret - 2 * c
    if direction == Direction.SELL_SIDE and held:
        return -ret - c
    return 0.0


def realized(direction: str | None, ret: float) -> float:
    """Return a call would have earned: long on buy_side, avoided move on sell_side, 0 for hold / no trade."""
    if direction == Direction.BUY_SIDE.value:
        return ret
    if direction == Direction.SELL_SIDE.value:
        return -ret
    return 0.0


def update_weight(ema: float, delta: float, cfg: DebateConfig) -> tuple[float, float]:
    ema2 = (1 - cfg.weight_ema_alpha) * ema + cfg.weight_ema_alpha * delta
    w = min(cfg.weight_max, max(cfg.weight_min, 1 + cfg.weight_k * ema2))
    return ema2, w


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Scoreboard:
    def __init__(self, session_factory, cfg: DebateConfig, seat_ids: list[str]):
        self._sf = session_factory
        self.cfg = cfg
        self.seat_ids = seat_ids

    def weights(self) -> dict[str, float]:
        with self._sf() as s:
            rows = {r.seat_id: r.weight for r in s.execute(select(SeatScore)).scalars()}
        return {seat: rows.get(seat, 1.0) for seat in self.seat_ids}

    def _apply(self, s, debate_id: int | None, deltas: list[tuple[str, float, str]]) -> None:
        agg: dict[str, float] = defaultdict(float)
        for seat, delta, reason in deltas:
            s.add(ScoreEvent(seat_id=seat, debate_id=debate_id, delta=delta, reason=reason, created_at=_now()))
            agg[seat] += delta
        for seat, total in agg.items():
            row = s.get(SeatScore, seat) or SeatScore(seat_id=seat, ema=0.0, weight=1.0, n=0)
            row.ema, row.weight = update_weight(row.ema, total, self.cfg)
            row.n += 1
            s.merge(row)

    def record_debate(self, debate_id: int, result: DebateResult, ref_price: float) -> int | None:
        # a deadlock is only penalised at grading time, and only if not trading turned out wrong
        # C45: when NO seat answered at all (calls blocked by the cost guard, a network or provider outage), it
        # says nothing about any seat, so nobody is penalised. C49: the same holds for a single seat no provider
        # could serve (free-tier rate limits hit some seats and not others): only a seat whose AI answered in the
        # wrong form is penalised (older results without the reason: as before)
        nobody = not any(o.valid for r in result.rounds for o in r)
        at_fault = sorted({o.seat_id for r in result.rounds for o in r if not o.valid and o.fail != "provider"})
        deltas = [] if nobody else [(seat, -self.cfg.invalid_penalty, "invalid") for seat in at_fault]
        final_dirs = {o.seat_id: DIRECTION_OF[o.action].value for o in result.rounds[-1] if o.valid}
        # control group, free: the same final opinions counted with equal weights (do learned weights help?)
        equal, _ = direction_vote(result.rounds[-1], {}) if final_dirs else (None, None)
        with self._sf() as s:
            from stockbot.settings_store import get_kv, set_kv
            key = f"debate_recorded:{debate_id}"
            recorded = get_kv(s, key)
            if recorded is not None:
                return recorded.get("decision_id")
            # Older rows have no marker. Their grades/decisions are already committed together.
            old_decision = s.execute(select(DecisionRow).where(DecisionRow.debate_id == debate_id)).scalars().first()
            old_grade = s.execute(select(DebateGradeRow).where(DebateGradeRow.debate_id == debate_id)).scalars().first()
            old_score = s.execute(select(ScoreEvent).where(ScoreEvent.debate_id == debate_id)).scalars().first()
            if old_decision is not None or old_grade is not None or old_score is not None:
                return old_decision.id if old_decision else None
            self._apply(s, debate_id, deltas)
            if final_dirs:
                s.add(DebateGradeRow(debate_id=debate_id, ticker=result.ticker, as_of=result.as_of, ref_price=ref_price,
                                     first_direction=result.first_direction.value if result.first_direction else None,
                                     final_direction=result.direction.value if result.direction else None,
                                     equal_direction=equal.value if equal else None,
                                     deadlock=result.deadlock, seat_directions=final_dirs, graded=False,
                                     held=result.held, regime=dict(result.meta.get("regime") or {}),
                                     scoring_version=SCORING_VERSION))
            decision_id = None
            if result.direction is not None:
                team_of = {o.seat_id: o.team.value for o in result.rounds[-1]}
                row = DecisionRow(debate_id=debate_id, ticker=result.ticker, as_of=result.as_of,
                                  direction=result.direction.value, ref_price=ref_price, graded=False,
                                  persuading_team=(result.persuasion.persuading_team.value
                                                   if result.persuasion.persuading_team else None),
                                  seat_directions=final_dirs, seat_teams=team_of)
                s.add(row)
                s.flush()
                decision_id = row.id
            set_kv(s, key, {"decision_id": decision_id})
            s.commit()
        return decision_id

    def grade_due(self, as_of: date, close_on: Callable[[str, date], float]) -> list[int]:
        """Grade every debate whose horizon has passed. Returns the graded decision ids."""
        h = self.cfg.grading_horizon_days
        graded: list[int] = []
        with self._sf() as s:
            def due(model):
                return [r for r in s.execute(select(model).where(model.graded.is_(False))).scalars()
                        if trading_days_between(r.as_of, as_of) >= h]

            def move(r) -> float | None:
                try:
                    exit_price = close_on(r.ticker, add_trading_days(r.as_of, h))
                except Exception:  # noqa: BLE001 — missing data: leave ungraded, retry next day
                    return None
                return exit_price / r.ref_price - 1 if r.ref_price else 0.0

            def individual(seat_directions: dict, ret: float) -> list[tuple[str, float, str]]:
                out = []
                for seat, sd in (seat_directions or {}).items():
                    pts = points(Direction(sd), ret, self.cfg)
                    if pts:
                        out.append((seat, pts, "individual"))
                return out

            for g in due(DebateGradeRow):
                ret = move(g)
                if ret is None:
                    continue
                deltas = individual(g.seat_directions, ret)
                if g.deadlock and abs(ret) > self.cfg.hold_band:  # sitting out was wrong
                    deltas += [(seat, -self.cfg.deadlock_penalty, "deadlock") for seat in self.seat_ids]
                self._apply(s, g.debate_id, deltas)
                g.graded, g.ret = True, ret
                g.net = self._net(g, ret)
            s.flush()
            has_grade_row = set(s.execute(select(DebateGradeRow.debate_id)).scalars())
            for d in due(DecisionRow):
                ret = move(d)
                if ret is None:
                    continue
                outcome = grade(Direction(d.direction), ret, self.cfg)
                # rows written before debate_grades existed still carry the individual grading
                deltas = [] if d.debate_id in has_grade_row else individual(d.seat_directions, ret)
                if d.persuading_team and outcome != "neutral":
                    pts = self.cfg.bonus if outcome == "correct" else -self.cfg.persuasion_penalty
                    deltas += [(seat, pts, "persuasion") for seat, t in (d.seat_teams or {}).items()
                               if t == d.persuading_team]
                self._apply(s, d.debate_id, deltas)
                d.graded, d.outcome, d.ret = True, outcome, ret
                graded.append(d.id)
            s.commit()
        return graded

    def _net(self, g: DebateGradeRow, ret: float) -> dict:
        def edge(d: str | None) -> float:
            return round(net_edge(Direction(d), bool(g.held), ret, self.cfg), 6) if d else 0.0

        return {"seats": {seat: edge(d) for seat, d in (g.seat_directions or {}).items()},
                "final": edge(g.final_direction), "first": edge(g.first_direction),
                "equal": edge(g.equal_direction), "cost_one_way": self.cfg.cost_one_way}

    def fill_horizons(self, as_of: date, close_on: Callable[[str, date], float]) -> int:
        """Record multi-horizon, benchmark and path data for every debate as the days pass.

        Missing prices never raise: that row is simply retried on a later day. Returns rows touched."""
        touched = 0
        with self._sf() as s:
            rows = s.execute(select(DebateGradeRow).where(DebateGradeRow.horizons_done.is_(False))).scalars().all()
            for r in rows:
                elapsed = trading_days_between(r.as_of, as_of)
                if elapsed < 1 or not r.ref_price:
                    continue
                try:
                    hz, bz = dict(r.horizons or {}), dict(r.bench_horizons or {})
                    bench0 = close_on(BENCHMARK, r.as_of)
                    for k in HORIZONS:
                        if k <= elapsed and str(k) not in hz:
                            day = add_trading_days(r.as_of, k)
                            hz[str(k)] = close_on(r.ticker, day) / r.ref_price - 1
                            bz[str(k)] = close_on(BENCHMARK, day) / bench0 - 1
                    done = elapsed >= HORIZONS[-1]
                    if done:
                        path = [close_on(r.ticker, add_trading_days(r.as_of, k)) / r.ref_price - 1
                                for k in range(1, HORIZONS[-1] + 1)]
                except Exception:  # noqa: BLE001 — data gaps must not break the daily cycle
                    continue
                r.horizons, r.bench_horizons = hz, bz
                if done:
                    r.max_up, r.max_down, r.horizons_done = max(path), min(path), True
                touched += 1
            s.commit()
        return touched

    def debate_value(self) -> dict:
        """Does rebuttal help? Compare the round-0 independent vote with the final decision on graded debates."""
        with self._sf() as s:
            rows = s.execute(select(DebateGradeRow).where(DebateGradeRow.graded.is_(True))).scalars().all()
        pairs = [(realized(r.first_direction, r.ret), realized(r.final_direction, r.ret), r) for r in rows]
        changed = [(v, d) for v, d, r in pairs if r.first_direction != r.final_direction]
        n = len(pairs)
        return {"n": n, "changed": len(changed),
                "debate_better": sum(1 for v, d in changed if d > v),
                "vote_better": sum(1 for v, d in changed if v > d),
                "vote_avg_ret": sum(v for v, _, _ in pairs) / n if n else None,
                "debate_avg_ret": sum(d for _, d, _ in pairs) / n if n else None,
                "equal_avg_ret": sum(realized(r.equal_direction, r.ret) for _, _, r in pairs) / n if n else None,
                "equal_differs": sum(1 for _, _, r in pairs if r.equal_direction != r.final_direction)}

    def summary_text(self) -> str:
        w = self.weights()
        lines = []
        with self._sf() as s:
            for seat in self.seat_ids:
                ev = s.execute(select(ScoreEvent.delta).where(ScoreEvent.seat_id == seat, ScoreEvent.reason == "individual")
                               .order_by(ScoreEvent.id.desc()).limit(20)).scalars().all()
                hits = sum(1 for x in ev if x > 0)
                rate = f"최근 {len(ev)}건 적중 {hits}" if ev else "채점 기록 없음"
                lines.append(f"- {seat}: 가중치 {w[seat]:.2f}, {rate}")
        return "\n".join(lines)
