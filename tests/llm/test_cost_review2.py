"""Codex §7.20 (COST-R6, COST-R7).

R6: after a start (restart lock only, e.g. a whole restore of a recent snapshot) the user who finds missing spend on
the provider consoles must be able to put it in with /costunlock recovery <today> <month> <total> (PIN), and the
restart confirmation must point there, not at an unlock without reconciliation. Other locks stay.
R7: the outside record is written under one lock (fresh database read, file read, merge, atomic write), so a late,
older writer can never move total / seq / day / month values backwards.
"""
import json
import threading
from datetime import timedelta
from pathlib import Path

import pytest
from pipe_fakes import make_deps
from test_cost_control import NOW, file_sf, tracker

from stockbot.llm.budget import MANUAL, RECOVERY, RESTART
from stockbot.telegram.commands import CommandService


def _ask(svc, text):
    r = svc.handle_text(111, text, NOW)
    return r.text if r else ""


def _pin(svc, text):
    assert "PIN" in _ask(svc, text)
    return _ask(svc, "1234")


@pytest.fixture
def d(tmp_path):
    deps = make_deps()
    deps.budget._cfg_fn = lambda: deps.runtime().cost
    deps.budget._wm = Path(tmp_path) / "cost_watermark.json"
    return deps


# ------------------------------------------------------------------ R6
def test_restart_confirmation_can_reconcile_console_amounts(d):
    """Whole restore of a recent snapshot: database and record agree (both old), only the restart lock is set.
    The consoles show 5,000 won the bot no longer knows about."""
    d.budget.startup_check(NOW)
    assert set(d.budget.locks(NOW)) == {RESTART}
    d.budget.set_lock(MANUAL, "사용자 비용 잠금")
    svc = CommandService(d, d.settings)
    text = _pin(svc, "/costunlock recovery 5000 5000 5000")
    sums = d.budget.spend_krw(NOW)
    assert (sums["day"], sums["month"], sums["total"]) == (pytest.approx(5_000),) * 3, text
    locks = d.budget.locks(NOW)
    assert RESTART not in locks and MANUAL in locks                   # paid resumes only with the other locks gone


def test_restart_unlock_points_at_reconciliation_not_at_costlock(d):
    d.budget.startup_check(NOW)
    text = _pin(CommandService(d, d.settings), "/costunlock restart")
    assert "/costunlock recovery 오늘 이번달 누적" in text and "/costlock 후" not in text


def test_restart_status_tells_how_to_reconcile_before_paid_resumes(d):
    from stockbot.llm.cost_ops import cost_text
    d.budget.startup_check(NOW)
    assert "/costunlock recovery 오늘 이번달 누적" in cost_text(d, NOW)


def test_reconciliation_without_any_lock_still_only_raises(d):
    d.budget.startup_check(NOW)
    d.budget.clear_lock(RESTART)
    d.budget.record_krw(3_000, NOW)
    svc = CommandService(d, d.settings)
    _pin(svc, "/costunlock recovery 1000 1000 1000")
    assert d.budget.spend_krw(NOW)["total"] == pytest.approx(3_000)
    _pin(svc, "/costunlock recovery 4000 4000 4000")
    assert d.budget.spend_krw(NOW)["total"] == pytest.approx(4_000)


def test_recovery_without_amounts_and_without_a_lock_says_so(d):
    d.budget.startup_check(NOW)
    d.budget.clear_lock(RESTART)
    assert "걸려 있지 않습니다" in _pin(CommandService(d, d.settings), "/costunlock recovery")


# ------------------------------------------------------------------ R7
def test_a_late_older_writer_never_moves_the_record_backwards(tmp_path):
    sf = file_sf(tmp_path)
    b = tracker(sf, tmp_path)
    b.startup_check(NOW)
    b.record_krw(100, NOW)
    wm = Path(tmp_path) / "cost_watermark.json"
    real_read = b._read_watermark
    paused, resume = threading.Event(), threading.Event()

    def slow_read():
        out = real_read()                       # the older writer has read the database (100) AND the file (100)
        if threading.current_thread().name == "older-heartbeat":
            paused.set()
            assert resume.wait(10)
        return out

    b._read_watermark = slow_read
    older = threading.Thread(target=lambda: b.heartbeat(NOW), name="older-heartbeat")
    older.start()
    assert paused.wait(10)
    newer = threading.Thread(target=lambda: b.record_krw(200, NOW), name="settle")
    newer.start()                                                      # commits 300, then waits for the record
    newer.join(0.5)
    resume.set()
    older.join(10), newer.join(10)
    assert not older.is_alive() and not newer.is_alive()
    rec = json.loads(wm.read_text(encoding="utf-8"))
    day = next(iter(rec["days"].values()))
    month = next(iter(rec["months"].values()))
    assert rec["total_krw"] == pytest.approx(300) and day == pytest.approx(300) and month == pytest.approx(300)
    assert rec["seq"] >= 2


def test_many_concurrent_writers_end_at_the_database_values(tmp_path):
    sf = file_sf(tmp_path)
    b = tracker(sf, tmp_path)
    b.startup_check(NOW)
    gate = threading.Barrier(12)

    def spend():
        gate.wait(5)
        b.record_krw(10, NOW)

    def beat(k):
        gate.wait(5)
        b.heartbeat(NOW + timedelta(seconds=k))

    ts = [threading.Thread(target=spend) for _ in range(6)] + [threading.Thread(target=beat, args=(k,))
                                                               for k in range(6)]
    [t.start() for t in ts]
    [t.join(20) for t in ts]
    rec = json.loads((Path(tmp_path) / "cost_watermark.json").read_text(encoding="utf-8"))
    assert rec["total_krw"] == pytest.approx(60) and rec["seq"] == 6
    assert not list(Path(tmp_path).glob("*.tmp"))                    # no temporary file left behind
