"""Telegram cost commands (plan §4.7, §9; C38): /cost, /costlock (no PIN: it only reduces spending),
/costunlock manual|recovery (PIN), /costlimit daily|monthly|call|total <원> (PIN), /paidseat <seat> on|off (PIN),
/freeverify <gemini|groq> <근거>|off (PIN). /resume never lifts a cost lock."""
from datetime import datetime, timedelta, timezone

import pytest
from pipe_fakes import make_deps

from stockbot.llm.budget import MANUAL, RECOVERY
from stockbot.telegram.commands import CommandService

NOW = datetime(2026, 12, 1, 6, 30, tzinfo=timezone.utc)


@pytest.fixture
def d():
    deps = make_deps()
    deps.budget._cfg_fn = lambda: deps.runtime().cost                 # like the app: limits read fresh
    return deps


def ask(svc, text, now=NOW):
    r = svc.handle_text(111, text, now)
    return r.text if r else ""


def pin(svc, cmd):
    first = ask(svc, cmd)
    assert "PIN" in first, first
    return ask(svc, "1234")


def test_cost_shows_krw_limits_locks_and_policy(d):
    d.budget.record_krw(1_200, NOW)
    text = ask(CommandService(d, d.settings), "/cost")
    for part in ("오늘 1,200원 / 5,000원", "이번 달 1,200원 / 160,000원", "누적 1,200원 / 1,000,000원",
                 "호출당 500원", "1달러 = 1,500원", "유료 AI: 꺼짐", "잠금 없음"):
        assert part in text, part


def test_costlock_needs_no_pin_and_resume_keeps_it(d):
    svc = CommandService(d, d.settings)
    assert "잠갔" in ask(svc, "/costlock")
    assert MANUAL in d.budget.locks(NOW)
    pin(svc, "/resume")
    assert MANUAL in d.budget.locks(NOW)                              # /resume is the trading pause, not cost


def test_costunlock_needs_the_pin_and_lifts_only_that_kind(d):
    svc = CommandService(d, d.settings)
    d.budget.set_lock(MANUAL, "x")
    d.budget.set_lock(RECOVERY, "y")
    ask(svc, "/costunlock manual")
    ask(svc, "9999")                                                  # wrong PIN
    assert MANUAL in d.budget.locks(NOW)
    assert "해제" in pin(svc, "/costunlock manual")
    locks = d.budget.locks(NOW)
    assert MANUAL not in locks and RECOVERY in locks


def test_costunlock_recovery_restores_lost_spend(d, tmp_path):
    from pathlib import Path
    d.budget._wm = Path(tmp_path) / "cost_watermark.json"
    d.budget.startup_check(NOW)
    d.budget.record_krw(2_000, NOW)
    d.budget._wm.write_text(d.budget._wm.read_text(encoding="utf-8").replace('"total_krw": 2000.0',
                                                                            '"total_krw": 5000.0'), encoding="utf-8")
    d.budget.set_lock(RECOVERY, "복원 의심")
    text = pin(CommandService(d, d.settings), "/costunlock recovery")
    assert "보정" in text and d.budget.spend_krw(NOW)["total"] == pytest.approx(5_000)


def test_costunlock_usage(d):
    assert "사용법" in ask(CommandService(d, d.settings), "/costunlock")


def test_costlimit_total_raise_needs_the_pin(d):
    svc = CommandService(d, d.settings)
    ask(svc, "/costlimit total 2000000")
    ask(svc, "0000")
    assert d.runtime().cost.total_cap_krw == 1_000_000
    assert "2,000,000원" in pin(svc, "/costlimit total 2,000,000")
    assert d.runtime().cost.total_cap_krw == 2_000_000 and d.budget.config().total_cap_krw == 2_000_000


@pytest.mark.parametrize("arg", ["", "total", "total abc", "weekly 100", "total -5", "total 0", "call 1e12"])
def test_costlimit_rejects_bad_input(d, arg):
    assert "사용법" in ask(CommandService(d, d.settings), f"/costlimit {arg}".strip())


def test_paidseat_on_off_needs_the_pin(d):
    svc = CommandService(d, d.settings)
    assert "news_macro" in pin(svc, "/paidseat news_macro on")
    assert d.runtime().cost.paid_seats == ["news_macro"]
    pin(svc, "/paidseat news_macro off")
    assert d.runtime().cost.paid_seats == []
    assert "사용법" in ask(svc, "/paidseat nope on")


def test_freeverify_records_evidence_expiry_and_the_key(d):
    from stockbot.llm.pricing import key_id
    d.settings.gemini_key = "GEMINI-TEST-KEY-123"
    svc = CommandService(d, d.settings)
    text = pin(svc, "/freeverify gemini AI Studio 키 페이지 Plan=Free 확인")
    rec = d.runtime().cost.free_verified["gemini"]
    assert "Plan=Free" in rec["evidence"] and "90일" in text
    assert rec["key_id"] == key_id("GEMINI-TEST-KEY-123") and "GEMINI-TEST-KEY" not in str(rec)
    until = datetime.fromisoformat(rec["until"])
    assert timedelta(days=89) < until - NOW <= timedelta(days=90)
    pin(svc, "/freeverify gemini off")
    assert "gemini" not in d.runtime().cost.free_verified
    assert "사용법" in ask(svc, "/freeverify openai 그냥")


def _verified(d, fam="groq", key="GROQ-TEST-KEY"):
    setattr(d.settings, f"{fam}_key", key)
    pin(CommandService(d, d.settings), f"/freeverify {fam} 콘솔 Free 플랜")
    return datetime.fromisoformat(d.runtime().cost.free_verified[fam]["until"])


def _texts(d):
    return [m.text for m in d.notifier.messages]


def test_free_expiry_reminds_once_per_stage(d):
    """C43: 14 / 7 / 1 days before and at expiry, one Telegram reminder each, never repeated (also not after a
    restart: the stage sent is stored with the verification)."""
    from stockbot.llm.cost_ops import free_expiry_check
    until = _verified(d)
    d.notifier.messages.clear()
    free_expiry_check(d, until - timedelta(days=30))
    assert _texts(d) == []
    for at, word in ((until - timedelta(days=13), "13일"), (until - timedelta(days=6, hours=1), "7일"),
                     (until - timedelta(hours=20), "1일"), (until + timedelta(minutes=1), "만료되었습니다")):
        free_expiry_check(d, at)
        free_expiry_check(d, at + timedelta(hours=1))           # hourly job: the same stage is not sent again
        texts = _texts(d)
        assert len(texts) == 1 and word in texts[0] and "/freeverify groq" in texts[0], (word, texts)
        d.notifier.messages.clear()
    free_expiry_check(d, until + timedelta(days=5))
    assert _texts(d) == []


def test_free_expiry_skips_stages_missed_while_down(d):
    from stockbot.llm.cost_ops import free_expiry_check
    until = _verified(d)
    d.notifier.messages.clear()
    free_expiry_check(d, until - timedelta(hours=3))            # bot was down at 14 and 7 days: only the latest
    free_expiry_check(d, until - timedelta(hours=2))
    assert len(_texts(d)) == 1 and "1일" in _texts(d)[0]


def test_reverify_restarts_the_reminders(d):
    from stockbot.llm.cost_ops import free_expiry_check
    until = _verified(d)
    free_expiry_check(d, until - timedelta(days=1))
    assert "warned" in d.runtime().cost.free_verified["groq"]
    _verified(d)                                                # a new verification has no stage sent yet
    assert "warned" not in d.runtime().cost.free_verified["groq"]


def test_free_expiry_reports_a_changed_key_once(d):
    from stockbot.llm.cost_ops import free_expiry_check
    _verified(d, "gemini", "GEMINI-OLD")
    d.settings.gemini_key = "GEMINI-NEW"
    d.notifier.messages.clear()
    free_expiry_check(d, NOW + timedelta(days=1))
    free_expiry_check(d, NOW + timedelta(days=2))
    texts = _texts(d)
    assert len(texts) == 1 and "키가 바뀌" in texts[0] and "/freeverify gemini" in texts[0]
    assert "GEMINI-NEW" not in texts[0] and "GEMINI-OLD" not in texts[0]


def test_freeverify_without_a_key_is_refused(d):
    text = pin(CommandService(d, d.settings), "/freeverify groq 무료 플랜")
    assert "키가 설정되어 있지 않아" in text and "groq" not in d.runtime().cost.free_verified


def test_costunlock_restart_confirms_paid_calls(d):
    from stockbot.llm.budget import RESTART
    d.budget.set_lock(RESTART, "재시작")
    text = pin(CommandService(d, d.settings), "/costunlock restart")
    assert "해제" in text and "콘솔" in text and RESTART not in d.budget.locks(NOW)


def test_costunlock_recovery_without_a_record_needs_console_amounts(d, tmp_path):
    from pathlib import Path
    d.budget._wm = Path(tmp_path) / "cost_watermark.json"          # no record file at all
    d.budget.set_lock(RECOVERY, "기록 없음")
    svc = CommandService(d, d.settings)
    assert "콘솔" in pin(svc, "/costunlock recovery")
    assert RECOVERY in d.budget.locks(NOW)
    text = pin(svc, "/costunlock recovery 1,200 $20 210000")       # $20 x 1,500 = 30,000
    assert "해제" in text and RECOVERY not in d.budget.locks(NOW)
    sums = d.budget.spend_krw(NOW)
    assert (sums["day"], sums["month"], sums["total"]) == (pytest.approx(1_200), pytest.approx(30_000),
                                                         pytest.approx(210_000))


@pytest.mark.parametrize("arg", ["recovery 1 2", "recovery a b c", "manual 1 2 3", "recovery 500 100 900", "later"])
def test_costunlock_rejects_bad_amounts(d, arg):
    assert "사용법" in ask(CommandService(d, d.settings), f"/costunlock {arg}")


def test_status_shows_krw_cost(d):
    from stockbot.telegram.commands import status_text
    d.budget.record_krw(300, NOW)
    assert "AI 비용 오늘 300원 / 5,000원" in status_text(d, NOW)
