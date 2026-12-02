"""/redebate (C45): when every debate of the latest closed session came back empty (no seat answered, e.g. AI calls
were blocked before /freeverify), run that session's post-close again before the next open. Plus: a debate in
which NO seat answered is a system failure, not a seat's fault, so it never costs a seat score."""
from datetime import datetime, timedelta

import pytest
from engine_helpers import SEAT_IDS
from pipe_fakes import NOW, OPEN, SESSION, make_deps, staged_orders
from sqlalchemy import func, select

from stockbot.llm.base import CostBlocked
from stockbot.models import DebateGradeRow, DebateRow, OpinionRow, OrderRow, ScoreEvent, SeatScore
from stockbot.pipeline.daily import DailyCycle
from stockbot.pipeline.redebate import redebate, redebate_check
from stockbot.settings_store import get_kv

LATER = NOW + timedelta(hours=4)


class BlockedRouter:
    """Every call refused before it is sent (cost guard: free provider not verified)."""

    def complete(self, seat, req, now):
        raise CostBlocked("무료 확인 전")


def _blocked_close(deps):
    working = deps.engine.router
    deps.engine.router = BlockedRouter()
    rep = DailyCycle(deps).post_close(SESSION, NOW)
    deps.engine.router = working
    return rep


def _count(deps, model, *where):
    with deps.session_factory() as s:
        return s.execute(select(func.count()).select_from(model).where(*where)).scalar()


def test_a_debate_nobody_answered_costs_no_seat_score():
    deps = make_deps()
    rep = _blocked_close(deps)
    assert len(rep.debates) == 5
    assert _count(deps, OpinionRow, OpinionRow.valid.is_(True)) == 0
    assert _count(deps, ScoreEvent) == 0 and _count(deps, SeatScore) == 0


def test_redebate_replaces_the_empty_debates_and_undoes_their_old_penalties():
    deps = make_deps()
    rep = _blocked_close(deps)
    empty = list(rep.debates)
    # the penalties older code gave these debates (as on the server today): undone exactly
    with deps.session_factory() as s:
        for did in empty:
            deps.scoreboard._apply(s, did, [(seat, -1.0, "invalid") for seat in SEAT_IDS])
        s.commit()
    assert all(w < 1.0 for w in deps.scoreboard.weights().values())

    session, ids, problem = redebate_check(deps, LATER)
    assert (session, sorted(ids), problem) == (SESSION, sorted(empty), "")
    text = redebate(deps, LATER)

    with deps.session_factory() as s:
        left = s.execute(select(DebateRow.id).where(DebateRow.as_of == SESSION)).scalars().all()
        assert len(left) == 5                                    # SQLite hands the freed ids out again
        for did in left:                                         # ... and every debate now is a new, answered one
            assert s.execute(select(OpinionRow.id).where(OpinionRow.debate_id == did,
                                                         OpinionRow.valid.is_(True))).first() is not None
        assert s.execute(select(func.count()).select_from(ScoreEvent)).scalar() == 0
        assert get_kv(s, f"done:post_close:{SESSION.isoformat()}")
    assert _count(deps, DebateGradeRow) == 5                      # stale 'recorded' markers would skip these
    assert all(w == pytest.approx(1.0) for w in deps.scoreboard.weights().values())
    assert staged_orders(deps)                                    # the new answers are traded as usual (semi)
    assert "5건" in text and "UP" in text


class OneSeatRouter:
    """Only one seat gets through, the rest hit the free daily quota (the server on 2026-12-02)."""

    def __init__(self, working):
        self.working = working

    def complete(self, seat, req, now):
        if seat in ("chart_indicator", "referee"):
            return self.working.complete(seat, req, now)
        from stockbot.llm.base import RateLimited
        raise RateLimited("daily quota", daily=True)


def test_redebate_runs_again_when_no_debate_reached_a_quorum():
    # C49: one seat answering is not a debate: nothing was decided, so the session may be debated again
    deps = make_deps()
    working = deps.engine.router
    deps.engine.router = OneSeatRouter(working)
    rep = DailyCycle(deps).post_close(SESSION, NOW)
    deps.engine.router = working
    assert _count(deps, OpinionRow, OpinionRow.valid.is_(True)) == len(rep.debates)   # one per debate
    assert _count(deps, ScoreEvent) == 0                         # nobody penalised for the provider's limit
    session, ids, problem = redebate_check(deps, LATER)
    assert problem == "" and sorted(ids) == sorted(rep.debates)
    text = redebate(deps, LATER)
    assert "5건" in text and "UP" in text and staged_orders(deps)


def test_redebate_refuses_when_the_session_already_has_answers():
    deps = make_deps()
    DailyCycle(deps).post_close(SESSION, NOW)
    session, ids, problem = redebate_check(deps, LATER)
    assert problem and "답한 토론" in problem
    assert "답한 토론" in redebate(deps, LATER)


def test_redebate_refuses_after_the_next_open_and_while_stopped():
    deps = make_deps()
    _blocked_close(deps)
    assert "다음 장" in redebate_check(deps, OPEN + timedelta(minutes=1))[2]
    from stockbot.telegram.commands import set_halted
    set_halted(deps, "test")
    assert "긴급 정지" in redebate_check(deps, LATER)[2]


def test_redebate_refuses_with_orders_still_waiting():
    deps = make_deps()
    _blocked_close(deps)
    with deps.session_factory() as s:
        s.add(OrderRow(idempotency_key="x", ticker="UP3", side="sell", qty=1, kind="stop_loss", status="staged",
                       created_at=datetime(2024, 6, 3)))
        s.commit()
    assert "주문" in redebate_check(deps, LATER)[2]


def test_redebate_refuses_when_a_later_score_change_blocks_an_exact_undo():
    deps = make_deps()
    rep = _blocked_close(deps)
    with deps.session_factory() as s:
        for did in rep.debates:
            deps.scoreboard._apply(s, did, [(SEAT_IDS[0], -1.0, "invalid")])
        deps.scoreboard._apply(s, None, [(SEAT_IDS[0], 0.5, "correct")])  # a later, unrelated grade
        s.commit()
    before = deps.scoreboard.weights()
    assert "점수" in redebate(deps, LATER)
    assert deps.scoreboard.weights() == before and _count(deps, DebateRow) == 5


def test_redebate_needs_a_finished_close():
    deps = make_deps()
    assert "아직" in redebate_check(deps, LATER)[2]


def test_telegram_redebate_asks_the_pin_and_runs_in_the_background():
    from stockbot.telegram.commands import CommandService
    deps = make_deps()
    _blocked_close(deps)
    started = []
    svc = CommandService(deps, deps.settings)
    svc._spawn = lambda fn: started.append(fn)
    assert "PIN" in svc.handle_text(111, "/redebate", LATER).text
    reply = svc.handle_text(111, "1234", LATER).text
    assert "다시 토론" in reply and len(started) == 1
    started[0]()                                                  # the background job: debates + a message
    assert any("토론 5건" in m.text for m in deps.notifier.messages)


def _web(deps, monkeypatch, jobs):
    from fastapi.testclient import TestClient

    from stockbot.web.app import create_app
    monkeypatch.setattr("stockbot.web.routes.spawn", lambda fn: jobs.append(fn))
    c = TestClient(create_app(deps, deps.settings, static_dir=None, now_fn=lambda: LATER))
    assert c.post("/api/login", json={"password": "pw"}).status_code == 200
    return c


def test_web_redebate_shows_the_check_and_needs_the_pin(monkeypatch):
    deps = make_deps()
    _blocked_close(deps)
    jobs = []
    c = _web(deps, monkeypatch, jobs)
    st = c.get("/api/redebate").json()
    assert st == {"session": SESSION.isoformat(), "empty": 5, "allowed": True, "reason": "", "running": False,
                  "debated": 5}
    assert c.post("/api/redebate", json={"pin": "0000"}).status_code == 403 and not jobs
    r = c.post("/api/redebate", json={"pin": "1234"})
    assert r.status_code == 200 and "다시 토론" in r.json()["message"] and len(jobs) == 1
    jobs[0]()
    assert any("토론 5건" in m.text for m in deps.notifier.messages)
    assert c.get("/api/redebate").json()["allowed"] is False         # answered now: not again


def test_web_redebate_refuses_with_the_reason(monkeypatch):
    deps = make_deps()
    DailyCycle(deps).post_close(SESSION, NOW)
    jobs = []
    c = _web(deps, monkeypatch, jobs)
    assert "답한 토론" in c.get("/api/redebate").json()["reason"]
    r = c.post("/api/redebate", json={"pin": "1234"})
    assert r.status_code == 409 and "답한 토론" in r.json()["detail"] and not jobs


def test_web_redebate_requires_login():
    from fastapi.testclient import TestClient

    from stockbot.web.app import create_app
    deps = make_deps()
    c = TestClient(create_app(deps, deps.settings, static_dir=None, now_fn=lambda: LATER))
    assert c.get("/api/redebate").status_code == 401 and c.post("/api/redebate", json={}).status_code == 401


def test_telegram_redebate_says_why_not_without_asking_the_pin():
    from stockbot.telegram.commands import CommandService
    deps = make_deps()
    DailyCycle(deps).post_close(SESSION, NOW)
    text = CommandService(deps, deps.settings).handle_text(111, "/redebate", LATER).text
    assert "PIN" not in text and "답한 토론" in text
