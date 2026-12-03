"""C54: /urgent shows today's emergency slots, candidates, verdicts and the tag weights that moved."""
from datetime import timedelta

from pipe_fakes import MARKET_OPEN_NOW, make_deps
from test_urgency import SESS, _one, put_bars

from stockbot.pipeline import urgency as U
from stockbot.telegram.commands import BOT_COMMANDS, HELP, CommandService


def test_urgent_reports_slots_verdicts_and_weights():
    d = make_deps(frames={})
    _one(d, debated=True)
    put_bars(d, "NVDA", SESS, -0.05)
    U.grade_candidates(d, SESS)
    text = CommandService(d, d.settings).handle_text(111, "/urgent", MARKET_OPEN_NOW + timedelta(minutes=5)).text
    assert "이번 장(2024-06-04) 1/3" in text and "NVDA" in text and "→ 긴급" in text
    assert "진짜 긴급 1" in text and "전쟁·지정학 1.05" in text


def test_urgent_is_listed():
    assert "urgent" in {c for c, _ in BOT_COMMANDS} and "/urgent" in HELP
