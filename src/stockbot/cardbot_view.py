"""C53 views of the card bot for Telegram and the web: its balance against the main bot, its card debates, their
graph, and a plain-language explanation made only on request (one free AI call, saved)."""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime

from sqlalchemy import func, select

from stockbot.models import DebateGradeRow, DebateRow, EquitySnapshot, LLMSpend

OFF = "카드 봇이 꺼져 있습니다 (서버 시작 때 만들지 못함)."
NO_DEBATE = "카드 토론 기록이 없습니다."
EXPLAIN_FAIL = "설명을 만들지 못했습니다 (AI 한도·장애). 잠시 뒤 다시 요청하세요."
EMERGENCY_NOTE = "카드 봇은 긴급 토론을 하지 않음 (무료 한도를 기존 봇에 남김)"
DIR_KO = {"buy_side": "매수 쪽", "sell_side": "매도 쪽", "hold": "보유·관망", None: "결정 없음"}


def _started(card) -> tuple[date | None, float | None]:
    from stockbot.cardbot import START_EQUITY_KEY, STARTED_KEY, _kv

    at = _kv(card, STARTED_KEY)
    eq = _kv(card, START_EQUITY_KEY)
    return (datetime.fromisoformat(at).date() if at else None), (float(eq) if eq else None)


def _hit_rate(sf, since: date | None, cfg) -> tuple[int, int]:
    from stockbot.debate.schema import Direction
    from stockbot.scoring.scoreboard import grade

    with sf() as s:
        q = select(DebateGradeRow).where(DebateGradeRow.graded.is_(True), DebateGradeRow.final_direction.is_not(None))
        if since is not None:
            q = q.where(DebateGradeRow.as_of >= since)
        rows = s.execute(q).scalars().all()
    hits = sum(grade(Direction(r.final_direction), r.ret, cfg) == "correct" for r in rows if r.ret is not None)
    return hits, len(rows)


def _avg_tokens(main, since: date | None) -> tuple[float | None, float | None]:
    from stockbot.debate.seats import DEFAULT_SEATS

    seats = [s.seat_id for s in DEFAULT_SEATS]
    with main.session_factory() as s:
        base = select(func.avg(LLMSpend.output_tokens)).where(LLMSpend.state == "settled")
        if since is not None:
            base = base.where(LLMSpend.kst_date >= since.isoformat())
        m = s.execute(base.where(LLMSpend.seat_id.in_(seats))).scalar_one()
        c = s.execute(base.where(LLMSpend.seat_id.like("card:%"), LLMSpend.seat_id != "card:reporter")).scalar_one()
    return (float(m) if m is not None else None), (float(c) if c is not None else None)


def _pairs(main, card, since: date | None) -> list[tuple[DebateRow, DebateRow | None]]:
    with card.session_factory() as s:
        rows = s.execute(select(DebateRow).order_by(DebateRow.id)).scalars().all()
    with main.session_factory() as s:
        q = select(DebateRow).where(DebateRow.kind == "regular")
        if since is not None:
            q = q.where(DebateRow.as_of >= since)
        mains = {(r.ticker, r.as_of): r for r in s.execute(q).scalars()}
    return [(r, mains.get((r.ticker, r.as_of))) for r in rows]


def summary(main, card, now: datetime) -> dict:
    from stockbot.cardbot import bot_equity

    since, start = _started(card)
    cfg = main.runtime().debate
    c_cash, c_pos, c_eq = bot_equity(card, now)
    m_cash, m_pos, m_eq = bot_equity(main, now)
    pairs = _pairs(main, card, since)
    both = [(c, m) for c, m in pairs if m is not None]
    c_hit, c_n = _hit_rate(card.session_factory, None, cfg)
    m_hit, m_n = _hit_rate(main.session_factory, since, cfg)
    tok_main, tok_card = _avg_tokens(main, since)

    def ret(eq):
        return eq / start - 1 if start else None

    return {
        "started": since.isoformat() if since else None, "start_equity": start,
        "card": {"cash": c_cash, "equity": c_eq, "return": ret(c_eq),
                 "positions": [p.model_dump() | {"pnl_pct": p.pnl_pct, "value": p.value} for p in c_pos.values()]},
        "main": {"cash": m_cash, "equity": m_eq, "return": ret(m_eq)},
        "debates": len(pairs), "compared": len(both),
        "agree_rate": (sum(c.direction == m.direction for c, m in both) / len(both)) if both else None,
        "card_hits": c_hit, "card_graded": c_n, "main_hits": m_hit, "main_graded": m_n,
        "tokens_main": tok_main, "tokens_card": tok_card, "note": EMERGENCY_NOTE,
    }


def _pct(v) -> str:
    return "—" if v is None else f"{v:+.1%}"


def summary_text(main, card, now: datetime) -> str:
    s = summary(main, card, now)
    rate = (lambda h, n: f"{h}/{n} ({h / n:.0%})" if n else "채점 전")
    tok = (lambda v: "—" if v is None else f"{v:,.0f}")
    lines = [f"🃏 카드 봇 (시작 {s['started'] or '—'}, 시작 자산 ${s['start_equity'] or 0:,.2f})",
             f"카드 봇: 자산 ${s['card']['equity']:,.2f} (현금 ${s['card']['cash']:,.2f}) 수익률 {_pct(s['card']['return'])}",
             f"기존 봇: 자산 ${s['main']['equity']:,.2f} 수익률 {_pct(s['main']['return'])}",
             f"카드 토론 {s['debates']}건 · 같은 날 같은 종목 비교 {s['compared']}건 · 결론 일치 "
             + ("—" if s["agree_rate"] is None else f"{s['agree_rate']:.0%}"),
             f"적중 (5거래일 뒤): 카드 {rate(s['card_hits'], s['card_graded'])} · 기존 {rate(s['main_hits'], s['main_graded'])}",
             f"좌석 1회 평균 출력 토큰: 카드 {tok(s['tokens_card'])} · 기존 {tok(s['tokens_main'])}",
             f"참고: {s['note']}",
             "/cardpos 보유 · /carddebates 토론 · /cardgraph 번호 · /explain 번호"]
    return "\n".join(lines)


def positions_text(card, now: datetime) -> str:
    from stockbot.cardbot import bot_equity

    cash, pos, eq = bot_equity(card, now)
    lines = [f"[카드 봇 모의 장부] 총 ${eq:,.2f} (현금 ${cash:,.2f})"]
    lines += [f"{p.ticker}: {p.qty}주 평단 ${p.avg_price:,.2f} 현재 ${p.last_price:,.2f} ({p.pnl_pct:+.1%})"
              for p in pos.values()] or ["보유 종목이 없습니다."]
    return "\n".join(lines)


def debates(main, card, limit: int = 20) -> list[dict]:
    since, _ = _started(card)
    with card.session_factory() as s:
        grades = {g.debate_id: g for g in s.execute(select(DebateGradeRow)).scalars()}
    out = []
    for c, m in reversed(_pairs(main, card, since)[-limit:]):
        g = grades.get(c.id)
        out.append({"id": c.id, "ticker": c.ticker, "as_of": c.as_of.isoformat(), "kind": c.kind,
                    "direction": c.direction, "deadlock": c.deadlock, "main_id": m.id if m else None,
                    "main_direction": m.direction if m else None,
                    "agree": (c.direction == m.direction) if m else None,
                    "ret": g.ret if g is not None and g.graded else None})
    return out


def debate(main, card, debate_id: int) -> dict | None:
    with card.session_factory() as s:
        r = s.get(DebateRow, debate_id)
    if r is None:
        return None
    with main.session_factory() as s:
        m = s.execute(select(DebateRow).where(DebateRow.ticker == r.ticker, DebateRow.as_of == r.as_of,
                                              DebateRow.kind == "regular")).scalars().first()
    res = r.result_json or {}
    meta = res.get("meta", {})
    return {"id": r.id, "ticker": r.ticker, "as_of": r.as_of.isoformat(), "direction": r.direction,
            "deadlock": r.deadlock, "rounds": res.get("rounds", []), "card_rounds": meta.get("card_rounds", []),
            "graph": meta.get("graph", {"nodes": [], "edges": []}), "calls": meta.get("calls"),
            "output_tokens": meta.get("output_tokens"), "explanation": r.referee_summary or "",
            "resolved": res.get("resolved"),
            "main": {"id": m.id, "direction": m.direction} if m else None}


def debate_text(main, card, debate_id: int) -> str:
    d = debate(main, card, debate_id)
    if d is None:
        return NO_DEBATE
    lines = [f"🃏 카드 토론 #{d['id']} {d['ticker']} ({d['as_of']}) — 결론 {DIR_KO.get(d['direction'], d['direction'])}",
             "기존 봇 같은 날: " + (f"#{d['main']['id']} {DIR_KO.get(d['main']['direction'], d['main']['direction'])}"
                                   if d["main"] else "토론 없음")]
    for rnd in d["rounds"]:
        if rnd:
            lines.append(f"\n[라운드 {rnd[0]['round']}]")
            lines += [f"- {o['rationale']}" for o in rnd]
    lines.append(f"\nAI 호출 {d['calls']}회 · 출력 토큰 {d['output_tokens']}")
    if d["explanation"]:
        lines.append(f"\n🗣 {d['explanation']}")
    return "\n".join(lines)


def graph_text(main, card, debate_id: int) -> str:
    d = debate(main, card, debate_id)
    if d is None:
        return NO_DEBATE
    g = d["graph"]
    cards = [n for n in g["nodes"] if n["kind"] == "card"]
    kinds = Counter(e["kind"] for e in g["edges"])
    rels = Counter(e["rel"] for e in g["edges"] if e["kind"] == "reply")
    label = {n["id"]: (f"{n['seat']}:{n['card']}{n['sign']}{n['power']}" if n["kind"] == "card"
                       else f"{n['seat']}({n['action']})") for n in g["nodes"]}
    lines = [f"🕸 카드 토론 #{d['id']} {d['ticker']} 그래프",
             f"카드 노드 {len(cards)}개 · 연결 " + ", ".join(f"{k} {v}" for k, v in kinds.items()),
             "응답 종류: " + (", ".join(f"{k} {v}" for k, v in rels.items()) or "없음"),
             "가장 많이 나온 카드: " + ", ".join(f"{c} {n}" for c, n in Counter(n["card"] for n in cards).most_common(5))]
    for e in g["edges"]:
        if e["kind"] in ("chain", "reply"):
            extra = f" [{e['rel']}{'/' + e['card'] if e.get('card') else ''}]" if e["kind"] == "reply" else ""
            lines.append(f"- R{e['src'].split(':')[0]} {e['kind']}: {label.get(e['src'], e['src'])} → "
                         f"{label.get(e['dst'], e['dst'])}{extra}")
    return "\n".join(lines[:60])


_EXPLAIN_SYSTEM = ("너는 카드로만 진행된 주식 토론을 사람에게 설명하는 해설자다. 좌석들은 문장 없이 카드만 냈다. "
                   "카드 코드: 부호 + 는 이 종목 가격에 오르게 함, - 는 내리게 함, 숫자는 세기 1~3, s 단기 m 중기, "
                   "p1>p2 는 p1 때문에 p2, ^좌석.카드:관계 는 다른 좌석 카드에 대한 응답(SUPPORT 지지, REBUT 반박, "
                   "CUT_LINK 연결 부정, DENY_FACT 사실 부정, PRICED_IN 이미 반영). 투자 권유 없이 사실대로 설명한다.")


def explain(main, card, debate_id: int, now: datetime) -> str:
    """The card debate in 5~8 Korean sentences: one free AI call on request, saved and reused."""
    from stockbot.llm.base import LLMError, LLMRequest

    d = debate(main, card, debate_id)
    if d is None:
        return NO_DEBATE
    if d["explanation"]:
        return d["explanation"]
    rounds = "\n".join(f"[라운드 {r[0]['round']}]\n" + "\n".join(f"- {o['rationale']}" for o in r)
                       for r in d["rounds"] if r)
    user = (f"종목 {d['ticker']}, 기준일 {d['as_of']}. 결론: {DIR_KO.get(d['direction'], d['direction'])}.\n{rounds}\n\n"
            "누가 어떤 카드로 어느 쪽을 주장했는지, 어떤 연결을 누가 반박하거나 끊었는지, 왜 그 결론이 됐는지 "
            "한국어 5~8문장으로 설명하라.")
    try:
        text = card.engine.router.complete("card:reporter", LLMRequest(system=_EXPLAIN_SYSTEM, user=user,
                                                                         max_tokens=1200, want_json=False),
                                           now).text.strip()
    except LLMError:
        return EXPLAIN_FAIL
    if not text:
        return EXPLAIN_FAIL
    with card.session_factory() as s:
        s.get(DebateRow, debate_id).referee_summary = text
        s.commit()
    return text


def equity_curves(main, card) -> dict:
    since, _ = _started(card)

    def rows(sf, start):
        with sf() as s:
            q = select(EquitySnapshot).order_by(EquitySnapshot.date)
            if start is not None:
                q = q.where(EquitySnapshot.date >= start)
            return [{"date": r.date.isoformat(), "equity": r.equity} for r in s.execute(q).scalars()]

    return {"card": rows(card.session_factory, None), "main": rows(main.session_factory, since)}


def weights(card) -> dict[str, float]:
    return card.scoreboard.weights()
