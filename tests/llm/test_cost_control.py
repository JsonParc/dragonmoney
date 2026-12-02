"""LLM cost control, stage 1 (plan docs/superpowers/specs/2026-12-01-llm-cost-control-plan.md §4, §6, §9; C24, C27, C38).

Every attempt reserves its worst case BEFORE the provider is called, in KRW at the fx fixed on that row, against
per-call (500), daily (5,000), monthly (160,000) and cumulative (1,000,000) limits, atomically. A result settles the
row once; a lost answer stays 'uncertain' at the reserved amount; a definite failure releases it. Free providers cost
0 only while the user verified them (with an expiry); otherwise they are priced at list price. Paid providers are
used only for seats the user selected, after the free ones failed. Cost locks are independent from the trading
pause, are not lifted by /resume, block paid calls and new buys, and keep sells / stop-losses."""
import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from llm_fakes import ScriptedClient
from sqlalchemy import select

from stockbot.config import CostConfig
from stockbot.db import init_db, make_engine, make_session_factory
from stockbot.llm.base import CostBlocked, LLMError, LLMRequest, LLMUncertain, RateLimited
from stockbot.llm.budget import MANUAL, RECOVERY, BudgetTracker
from stockbot.llm.router import LLMRouter, complete_json
from stockbot.models import LLMSpend

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 1, 6, 30, tzinfo=timezone.utc)          # 15:30 KST, Dec 1
FREE_OK = {"fake": {"until": "2027-03-01T00:00:00+00:00", "evidence": "test key, billing off"}}


def req(user="hello", max_tokens=800, **kw):
    return LLMRequest(system="sys", user=user, max_tokens=max_tokens, **kw)


def file_sf(tmp_path, name="cost.db"):
    engine = make_engine(f"sqlite:///{Path(tmp_path) / name}")
    init_db(engine)
    return make_session_factory(engine)


def tracker(sf, tmp_path=None, **cfg):
    cfg.setdefault("free_verified", FREE_OK)
    wm = Path(tmp_path) / "cost_watermark.json" if tmp_path is not None else None
    return BudgetTracker(sf, CostConfig(**cfg), watermark_path=wm)


def paid(model="gpt-5-mini", text="p", provider="openai"):
    return ScriptedClient([text], is_free=False, provider=provider, model=model)


def free(text="f", provider="fake", model="fake-1"):
    return ScriptedClient([text], is_free=True, provider=provider, model=model)


def rows(sf):
    with sf() as s:
        return s.execute(select(LLMSpend).order_by(LLMSpend.id)).scalars().all()


# ------------------------------------------------------------------ pricing and free status
def test_verified_free_call_costs_nothing(session_factory):
    b = tracker(session_factory)
    r = LLMRouter({"s": [free()]}, b).complete("s", req(), NOW)
    assert r.text == "f"
    (row,) = rows(session_factory)
    assert row.state == "settled" and row.cost_krw == 0 and row.free_status == "FREE_VERIFIED"


def test_unverified_free_provider_is_treated_as_paid(session_factory):
    """C39 (replaces 'priced at list price'): not called unless the seat may use paid providers."""
    b = tracker(session_factory, free_verified={})
    g = free(provider="gemini", model="gemini-2.5-flash")
    with pytest.raises(LLMError):
        LLMRouter({"s": [g]}, b).complete("s", req(), NOW)
    assert g.calls == [] and rows(session_factory) == []


def test_expired_free_verification_is_treated_as_paid(session_factory):
    b = tracker(session_factory, free_verified={"gemini": {"until": "2026-11-01T00:00:00+00:00", "evidence": "x"}})
    g = free(provider="gemini", model="gemini-2.5-flash")
    with pytest.raises(LLMError):
        LLMRouter({"s": [g]}, b).complete("s", req(), NOW)
    assert g.calls == []


def test_unknown_price_blocks_before_the_call(session_factory):
    b = tracker(session_factory, free_verified={})
    c = free(model="mystery-model")
    with pytest.raises(LLMError):
        LLMRouter({"s": [c]}, b).complete("s", req(), NOW)
    assert c.calls == [] and rows(session_factory) == []


def test_per_call_cap_500_krw(session_factory):
    b = tracker(session_factory, paid_seats=["s"])
    c = paid(model="claude-opus-5-5", provider="anthropic")
    with pytest.raises(LLMError):                                # 16,000 out x $20/M x 1,500 = 480 + 5,003 in = 30
        LLMRouter({"s": [c]}, b).complete("s", req(user="x" * 5000, max_tokens=16000), NOW)
    assert c.calls == []


def test_free_calls_are_count_limited(session_factory):
    b = tracker(session_factory, free_daily_calls=2)
    r = LLMRouter({"s": [free()]}, b)
    r.complete("s", req("a"), NOW)
    r.complete("s", req("b"), NOW)
    with pytest.raises(LLMError):
        r.complete("s", req("c"), NOW)


# ------------------------------------------------------------------ limits
def _spend(b, krw, now=NOW):
    """A settled row of `krw` won (direct record)."""
    b.record_krw(krw, now, provider="test")


def test_daily_cap_blocks_and_the_next_kst_day_allows(session_factory):
    b = tracker(session_factory, paid_seats=["s"])
    _spend(b, 4_990)
    c = paid()
    with pytest.raises(LLMError):
        LLMRouter({"s": [c]}, b).complete("s", req(user="x" * 3000, max_tokens=4000), NOW)
    assert c.calls == []
    tomorrow = datetime(2026, 12, 1, 15, 5, tzinfo=timezone.utc)   # 00:05 KST Dec 2
    LLMRouter({"s": [c]}, b).complete("s", req(user="x" * 3000, max_tokens=4000), tomorrow)
    assert len(c.calls) == 1


def test_monthly_cap(session_factory):
    b = tracker(session_factory, paid_seats=["s"])
    for d in range(1, 34):                                         # 33 x 4,999 = 164,967 in November (KST)
        _spend(b, 4_999, datetime(2026, 11, 1, 3, tzinfo=timezone.utc) + timedelta(hours=20 * d))
    nov = datetime(2026, 11, 30, 5, tzinfo=timezone.utc)
    with pytest.raises(LLMError):
        LLMRouter({"s": [paid()]}, b).complete("s", req(user="x" * 3000, max_tokens=4000), nov)
    LLMRouter({"s": [paid()]}, b).complete("s", req(user="x" * 3000, max_tokens=4000), NOW)  # December


def test_total_cap_survives_month_change_and_lifts_only_by_raising(session_factory):
    b = tracker(session_factory, paid_seats=["s"], total_cap_krw=10_000)
    _spend(b, 10_000, datetime(2026, 10, 10, tzinfo=timezone.utc))   # two months ago: still counts
    with pytest.raises(LLMError):
        LLMRouter({"s": [paid()]}, b).complete("s", req(user="x" * 3000), NOW)
    assert "누적" in (b.buy_block_reason(NOW) or "")
    b.cfg.total_cap_krw = 20_000                                    # the PIN-gated raise
    LLMRouter({"s": [paid()]}, b).complete("s", req(user="x" * 3000), NOW)


def test_concurrent_reservations_never_exceed_the_cap(tmp_path):
    sf = file_sf(tmp_path)
    b = tracker(sf, paid_seats=["s"])
    gate = threading.Barrier(8)
    started = []

    class Slow:
        provider, model, is_free, supports_image = "openai", "gpt-5-mini", False, True

        def complete(self, r):
            started.append(1)
            from stockbot.llm.base import LLMResponse
            return LLMResponse(text="ok", provider="openai", model="gpt-5-mini", input_tokens=0, output_tokens=0)

    router = LLMRouter({"s": [Slow()]}, b)
    one = b.quote(Slow(), req(user="x" * 3000, max_tokens=4000), NOW).reserved_krw
    b.cfg.daily_cap_krw = one * 3.5                                 # exactly three reservations fit
    errors = []

    def run():
        gate.wait(5)
        try:
            router.complete("s", req(user="x" * 3000, max_tokens=4000), NOW)
        except LLMError:
            pass
        except Exception as e:  # pragma: no cover
            errors.append(e)

    ts = [threading.Thread(target=run) for _ in range(8)]
    [t.start() for t in ts]
    [t.join(20) for t in ts]
    assert not errors
    assert len(started) == 3
    assert sum(r.reserved_krw for r in rows(sf)) <= b.cfg.daily_cap_krw


# ------------------------------------------------------------------ settle / uncertain / release
def test_lost_answer_stays_uncertain_at_the_reserved_amount(session_factory):
    b = tracker(session_factory, paid_seats=["s"])
    with pytest.raises(LLMError):
        LLMRouter({"s": [ScriptedClient([LLMUncertain("timeout")], is_free=False, provider="openai",
                                        model="gpt-5-mini")]}, b).complete("s", req(), NOW)
    (row,) = rows(session_factory)
    assert row.state == "uncertain" and b.spend_krw(NOW)["day"] == pytest.approx(row.reserved_krw)


def test_definite_failure_releases(session_factory):
    b = tracker(session_factory, paid_seats=["s"])
    with pytest.raises(LLMError):
        LLMRouter({"s": [ScriptedClient([RateLimited("429")], is_free=False, provider="openai",
                                        model="gpt-5-mini")]}, b).complete("s", req(), NOW)
    (row,) = rows(session_factory)
    assert row.state == "released" and b.spend_krw(NOW)["day"] == 0


def test_a_row_is_settled_only_once(session_factory):
    b = tracker(session_factory, paid_seats=["s"])
    c = paid()
    LLMRouter({"s": [c]}, b).complete("s", req(), NOW)
    (row,) = rows(session_factory)
    before = b.spend_krw(NOW)["day"]
    from stockbot.llm.budget import Reservation
    from stockbot.llm.base import LLMResponse
    again = Reservation(call_id=row.call_id, row_id=row.id, reserved_usd=row.reserved_usd,
                        reserved_krw=row.reserved_krw, krw_per_usd=row.krw_per_usd, free=False, price=(0.25, 2.0))
    b.settle(again, LLMResponse(text="", provider="openai", model="gpt-5-mini", input_tokens=10**6, output_tokens=0))
    assert b.spend_krw(NOW)["day"] == before


def test_every_attempt_is_reserved_separately(session_factory):
    """JSON re-request and provider fallback: one ledger row per provider call."""
    b = tracker(session_factory)
    a = ScriptedClient([RateLimited("429")], provider="fake", model="fake-1")
    c = ScriptedClient(["not json", '{"v": 1}'], provider="fake", model="fake-1")
    from pydantic import BaseModel

    class V(BaseModel):
        v: int
    obj, _ = complete_json(LLMRouter({"s": [a, c]}, b), "s", req(), V, NOW)
    assert obj.v == 1
    states = [r.state for r in rows(session_factory)]
    assert states == ["released", "settled", "released", "settled"]   # a, c (bad json), a, c


def test_fx_is_fixed_per_row(session_factory):
    b = tracker(session_factory, paid_seats=["s"], free_verified={})
    LLMRouter({"s": [paid()]}, b).complete("s", req(), NOW)
    day = b.spend_krw(NOW)["day"]
    b.cfg.krw_per_usd = 3000
    assert b.spend_krw(NOW)["day"] == day                        # past rows keep their own fx
    LLMRouter({"s": [paid(text="q")]}, b).complete("s", req(user="other"), NOW)
    assert rows(session_factory)[-1].krw_per_usd == 3000


def test_kst_day_and_month_of_a_reservation(session_factory):
    b = tracker(session_factory, paid_seats=["s"])
    late = datetime(2026, 11, 30, 14, 59, tzinfo=timezone.utc)   # 23:59 KST Nov 30
    LLMRouter({"s": [paid()]}, b).complete("s", req(), late)
    (row,) = rows(session_factory)
    assert row.kst_date == "2026-11-30" and row.kst_month == "2026-11"


def test_actual_cost_above_the_reservation_is_recorded(session_factory):
    b = tracker(session_factory, paid_seats=["s"])
    big = ScriptedClient(["p"], is_free=False, provider="openai", model="gpt-5-mini")
    big.complete = lambda r: __import__("stockbot.llm.base", fromlist=["LLMResponse"]).LLMResponse(
        text="p", provider="openai", model="gpt-5-mini", input_tokens=200_000, output_tokens=0)
    LLMRouter({"s": [big]}, b).complete("s", req(), NOW)
    (row,) = rows(session_factory)
    assert row.cost_krw > row.reserved_krw


# ------------------------------------------------------------------ paid policy and cache
def test_paid_provider_skipped_for_an_unselected_seat(session_factory):
    b = tracker(session_factory)
    p = paid()
    with pytest.raises(LLMError):
        LLMRouter({"s": [ScriptedClient([RateLimited("429")]), p]}, b).complete("s", req(), NOW)
    assert p.calls == []


def test_paid_provider_used_only_after_free_failed_for_a_selected_seat(session_factory):
    b = tracker(session_factory, paid_seats=["s"])
    p, f = paid(), free()
    assert LLMRouter({"s": [p, f]}, b).complete("s", req(), NOW).text == "f"   # free first, whatever the order
    assert p.calls == []
    f2 = ScriptedClient([RateLimited("429")])
    assert LLMRouter({"s": [p, f2]}, b).complete("s", req(user="z"), NOW).text == "p"


def test_cache_hit_reserves_nothing(session_factory):
    from stockbot.llm.cache import CachedClient
    b = tracker(session_factory, paid_seats=["s"], free_verified={})
    inner = paid()
    c = CachedClient(inner, session_factory)
    r = LLMRouter({"s": [c]}, b)
    r.complete("s", req(), NOW)
    n = len(rows(session_factory))
    assert r.complete("s", req(), NOW).cached
    assert len(rows(session_factory)) == n and len(inner.calls) == 1


# ------------------------------------------------------------------ locks
def test_manual_lock_blocks_paid_keeps_verified_free(session_factory):
    b = tracker(session_factory, paid_seats=["s"])
    b.set_lock(MANUAL, "사용자 비용 잠금")
    p = paid()
    with pytest.raises(LLMError):
        LLMRouter({"s": [p]}, b).complete("s", req(), NOW)
    assert p.calls == []
    assert LLMRouter({"s": [free()]}, b).complete("s", req(), NOW).text == "f"
    assert b.buy_block_reason(NOW)


def test_cap_reached_blocks_buys(session_factory):
    b = tracker(session_factory)
    assert b.buy_block_reason(NOW) is None
    _spend(b, 5_000)
    assert "하루" in b.buy_block_reason(NOW)
    assert b.buy_block_reason(NOW + timedelta(days=1)) is None


def test_resume_does_not_lift_cost_locks(session_factory):
    from pipe_fakes import make_deps
    from stockbot.telegram.commands import resume_trading
    d = make_deps()
    d.budget.set_lock(MANUAL, "x")
    resume_trading(d)
    assert MANUAL in d.budget.locks(NOW)


# ------------------------------------------------------------------ restart / restore
def test_startup_turns_reserved_into_uncertain_and_locks(tmp_path):
    sf = file_sf(tmp_path)
    b = tracker(sf, tmp_path, paid_seats=["s"])
    b.startup_check(NOW)
    b.clear_lock("COST_RESTART")                                      # the user confirmed after the start
    res = b.reserve("s", paid(), req(), NOW)                          # process dies here
    b2 = tracker(sf, tmp_path, paid_seats=["s"])
    problems = b2.startup_check(NOW + timedelta(minutes=2))
    assert problems and RECOVERY in b2.locks(NOW)
    (row,) = rows(sf)
    assert row.state == "uncertain" and b2.spend_krw(NOW)["day"] == pytest.approx(res.reserved_krw)


def test_clean_restart_does_not_lock(tmp_path):
    sf = file_sf(tmp_path)
    b = tracker(sf, tmp_path, paid_seats=["s"])
    assert b.startup_check(NOW) == []
    b.clear_lock("COST_RESTART")
    LLMRouter({"s": [paid()]}, b).complete("s", req(), NOW)
    b2 = tracker(sf, tmp_path, paid_seats=["s"])
    assert b2.startup_check(NOW + timedelta(minutes=5)) == []
    assert set(b2.locks(NOW)) == {"COST_RESTART"}                     # only the per-start paid lock (C39)


def test_old_db_restored_under_a_newer_watermark_locks_and_unlock_restores_the_spend(tmp_path):
    import sqlite3
    sf = file_sf(tmp_path, "live.db")
    b = tracker(sf, tmp_path, paid_seats=["s"])
    b.startup_check(NOW)
    _spend(b, 1_000)
    src, dst = sqlite3.connect(Path(tmp_path) / "live.db"), sqlite3.connect(Path(tmp_path) / "old.db")
    src.backup(dst)                                                   # the backup (WAL-safe copy)
    src.close(), dst.close()
    _spend(b, 3_000)
    total = b.spend_krw(NOW)["total"]
    # restore: the bot now runs on the old DB file (same db id), the watermark file is the newer one
    sf_old = make_session_factory(make_engine(f"sqlite:///{Path(tmp_path) / 'old.db'}"))
    b_old = tracker(sf_old, tmp_path, paid_seats=["s"])
    assert b_old.startup_check(NOW + timedelta(minutes=5))
    assert RECOVERY in b_old.locks(NOW)
    p = paid()
    with pytest.raises(LLMError):
        LLMRouter({"s": [p]}, b_old).complete("s", req(), NOW)
    assert p.calls == [] and b_old.buy_block_reason(NOW)
    assert LLMRouter({"s": [free()]}, b_old).complete("s", req(), NOW).text == "f"   # verified free still works
    ok, msg = b_old.unlock_recovery(NOW)
    assert ok and "보정" in msg and RECOVERY not in b_old.locks(NOW)
    assert b_old.spend_krw(NOW)["total"] == pytest.approx(total)      # the lost 3,000 won is back


def test_missing_watermark_with_a_ledger_locks(tmp_path):
    sf = file_sf(tmp_path)
    b = tracker(sf, tmp_path)
    b.startup_check(NOW)
    _spend(b, 100)
    (Path(tmp_path) / "cost_watermark.json").unlink()
    assert tracker(sf, tmp_path).startup_check(NOW)


def test_unreadable_watermark_locks(tmp_path):
    sf = file_sf(tmp_path)
    tracker(sf, tmp_path).startup_check(NOW)
    (Path(tmp_path) / "cost_watermark.json").write_text("{garbage", encoding="utf-8")
    assert tracker(sf, tmp_path).startup_check(NOW)


def test_other_db_id_locks(tmp_path):
    sf = file_sf(tmp_path, "a.db")
    tracker(sf, tmp_path).startup_check(NOW)
    sf2 = file_sf(tmp_path, "b.db")                                   # a different (e.g. replaced) database
    assert tracker(sf2, tmp_path).startup_check(NOW)


def test_stale_heartbeat_locks_paid_calls(tmp_path):
    """A whole-disk restore brings the watermark back too; its old heartbeat gives it away (C38)."""
    sf = file_sf(tmp_path)
    b = tracker(sf, tmp_path)
    b.startup_check(NOW)
    b.heartbeat(NOW + timedelta(hours=1))
    b2 = tracker(sf, tmp_path)
    assert b2.startup_check(NOW + timedelta(hours=26))
    assert RECOVERY in b2.locks(NOW)


def test_heartbeat_keeps_a_short_restart_clean(tmp_path):
    sf = file_sf(tmp_path)
    b = tracker(sf, tmp_path)
    b.startup_check(NOW)
    for h in range(0, 30, 6):
        b.heartbeat(NOW + timedelta(hours=h))
    assert tracker(sf, tmp_path).startup_check(NOW + timedelta(hours=30)) == []


def test_watermark_never_holds_secrets_or_moves_backwards(tmp_path):
    sf = file_sf(tmp_path)
    b = tracker(sf, tmp_path)
    b.startup_check(NOW)
    _spend(b, 700)
    wm = json.loads((Path(tmp_path) / "cost_watermark.json").read_text(encoding="utf-8"))
    assert set(wm) == {"db_id", "seq", "total_krw", "days", "months", "heartbeat_at"}
    assert wm["total_krw"] == pytest.approx(700) and sum(wm["days"].values()) == pytest.approx(700)


# ------------------------------------------------------------------ legacy ledger
def test_legacy_usd_rows_are_migrated_unchanged(session_factory):
    with session_factory() as s:
        s.add(LLMSpend(month="2026-11", provider="openai", model="gpt-5-mini", cost_usd=0.5,
                       at=datetime(2026, 11, 20, 3)))
        s.commit()
    b = tracker(session_factory)
    (row,) = rows(session_factory)
    assert row.state == "settled" and row.cost_usd == 0.5 and row.cost_krw == pytest.approx(750)
    assert row.price_version == "legacy" and row.kst_month == "2026-11"
    assert b.spend_krw(NOW)["total"] == pytest.approx(750)


def test_verified_free_calls_go_on_after_a_cap_is_reached(session_factory):
    b = tracker(session_factory, paid_seats=["s"])
    _spend(b, 6_000)                                                  # today's cap exceeded
    p = paid()
    assert LLMRouter({"s": [p, free()]}, b).complete("s", req(), NOW).text == "f"
    assert p.calls == []


# ------------------------------------------------------------------ app wiring
def _app(tmp_path):
    from stockbot.app_factory import build_deps
    from stockbot.config import Settings
    sf = file_sf(tmp_path, "bot.db")
    settings = Settings(_env_file=None, web_password="pw", pin="1234", secret_key="k", telegram_chat_ids=[111],
                        data_dir=tmp_path)
    return build_deps(settings, session_factory=sf)


def test_app_shares_one_cost_guard_with_fresh_limits(tmp_path):
    d = _app(tmp_path)
    assert d.router.budget is d.budget
    assert d.budget._wm == Path(tmp_path) / "cost_watermark.json"
    cfg = d.runtime()
    cfg.cost.daily_cap_krw = 1234
    d.save_runtime(cfg)
    assert d.budget.config().daily_cap_krw == 1234                    # the runtime value, read fresh


def test_app_executor_refuses_buys_under_a_cost_lock(tmp_path):
    d = _app(tmp_path)
    assert d.executor.buy_block_fn() is None
    d.budget.set_lock(MANUAL, "사용자 비용 잠금")
    assert "AI 비용" in d.executor.buy_block_fn()


def test_router_treats_a_failing_cost_check_as_blocked(session_factory):
    b = tracker(session_factory)

    def boom(*a, **k):
        raise RuntimeError("db locked")
    b.reserve = boom
    c = free()
    with pytest.raises(LLMError):
        LLMRouter({"s": [c]}, b).complete("s", req(), NOW)
    assert c.calls == []


def test_a_failing_settle_keeps_the_answer(session_factory):
    b = tracker(session_factory)

    def boom(*a, **k):
        raise RuntimeError("db locked")
    b.settle = boom
    assert LLMRouter({"s": [free()]}, b).complete("s", req(), NOW).text == "f"
    assert rows(session_factory)[0].state == "reserved"               # becomes 'uncertain' at the next start


def test_scheduler_start_runs_the_restore_check_and_heartbeats(tmp_path, monkeypatch):
    from stockbot import scheduler as sch
    d = _app(tmp_path)
    jobs = []

    class FakeSched:
        def __init__(self, **kw):
            pass

        def add_job(self, fn, *a, **kw):
            jobs.append((kw.get("id"), fn))

        def start(self):
            pass
    monkeypatch.setattr("apscheduler.schedulers.background.BackgroundScheduler", FakeSched)
    sch.start_scheduler(d, cycle=None, watcher=None)
    assert (Path(tmp_path) / "cost_watermark.json").exists()          # startup_check wrote the first record
    assert "cost_heartbeat" in [j for j, _ in jobs]
    assert "free_expiry" in [j for j, _ in jobs]                    # C43 reminders
