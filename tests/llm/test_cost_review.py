"""Codex §7.18 re-review of cost control stage 1 (COST-R1..R5) and the user's decisions C39:
- an unverified free-tier key is treated exactly like a paid provider (paid seats only, list price), and a free
  verification belongs to one API key (a replaced key needs a new verification);
- every restart locks paid calls (not verified-free calls, not buys) until the user confirms (/costunlock restart),
  because a whole-disk restore of a recent snapshot cannot be told from a restart.
"""
import sqlite3
import struct
import zlib
from datetime import timedelta
from pathlib import Path

import pytest
from llm_fakes import ScriptedClient
from test_cost_control import NOW, _spend, file_sf, free, paid, req, rows, tracker

from stockbot.db import make_engine, make_session_factory
from stockbot.llm.base import LLMBilledFailure, LLMError, LLMResponse
from stockbot.llm.budget import AUDIT_KEY, RECOVERY, RESTART
from stockbot.llm.pricing import MESSAGE_OVERHEAD, image_token_bound, input_token_bound, key_id, list_price
from stockbot.llm.router import LLMRouter
from stockbot.settings_store import get_kv


def _paid_req():
    return req(user="hello", max_tokens=800)


def _started(sf, tmp_path, **cfg):
    b = tracker(sf, tmp_path, **cfg)
    b.startup_check(NOW)
    b.clear_lock(RESTART)
    return b


def _backup(tmp_path, name, dst):
    src, out = sqlite3.connect(Path(tmp_path) / name), sqlite3.connect(Path(tmp_path) / dst)
    src.backup(out)
    src.close(), out.close()


def _old(tmp_path, **cfg):
    return tracker(make_session_factory(make_engine(f"sqlite:///{Path(tmp_path) / 'old.db'}")), tmp_path, **cfg)


# ------------------------------------------------------------------ R1: only irreversible spend is recorded
def test_r1_a_released_reservation_never_becomes_restore_spend(tmp_path):
    sf = file_sf(tmp_path)
    b = _started(sf, tmp_path, paid_seats=["s"])
    r = b.reserve("s", paid(), _paid_req(), NOW)
    b.heartbeat(NOW)                                                 # written while the reservation is open
    b.release(r)
    assert b.spend_krw(NOW)["total"] == 0
    assert tracker(sf, tmp_path).startup_check(NOW + timedelta(minutes=1)) == []


def test_r1_parallel_open_reservations_are_not_written_as_spend(tmp_path):
    sf = file_sf(tmp_path)
    b = _started(sf, tmp_path, paid_seats=["s"])
    r1 = b.reserve("s", paid(), _paid_req(), NOW)
    r2 = b.reserve("s", paid(), _paid_req(), NOW)
    b.settle(r1, LLMResponse(text="", provider="openai", model="gpt-5-mini", input_tokens=10, output_tokens=5))
    b.release(r2)
    assert tracker(sf, tmp_path).startup_check(NOW + timedelta(minutes=1)) == []


def test_r1_a_real_restore_is_still_detected(tmp_path):
    sf = file_sf(tmp_path, "live.db")
    b = _started(sf, tmp_path)
    _backup(tmp_path, "live.db", "old.db")
    _spend(b, 50)
    assert _old(tmp_path).startup_check(NOW + timedelta(minutes=5))


# ------------------------------------------------------------------ R2: lost spend goes back on its own day
def test_r2_same_day_restore_keeps_the_days_spend(tmp_path):
    sf = file_sf(tmp_path, "live.db")
    b = _started(sf, tmp_path)
    _backup(tmp_path, "live.db", "old.db")
    _spend(b, 5_000)
    old = _old(tmp_path)
    assert old.startup_check(NOW + timedelta(minutes=5))
    ok, _ = old.unlock_recovery(NOW)
    assert ok
    sums = old.spend_krw(NOW)
    assert sums["day"] == pytest.approx(5_000) and sums["month"] == pytest.approx(5_000)
    assert sums["total"] == pytest.approx(5_000)


def test_r2_each_lost_day_goes_back_on_its_own_day(tmp_path):
    sf = file_sf(tmp_path, "live.db")
    b = _started(sf, tmp_path)
    _backup(tmp_path, "live.db", "old.db")
    yesterday = NOW - timedelta(days=1)
    _spend(b, 700, yesterday)
    _spend(b, 300, NOW)
    old = _old(tmp_path)
    old.startup_check(NOW + timedelta(minutes=5))
    old.unlock_recovery(NOW)
    assert old.spend_krw(yesterday)["day"] == pytest.approx(700)
    assert old.spend_krw(NOW)["day"] == pytest.approx(300)
    assert old.spend_krw(NOW)["total"] == pytest.approx(1_000)


# ------------------------------------------------------------------ R3: no evidence, no automatic unlock
def test_r3_missing_record_keeps_the_lock_until_console_amounts_are_given(tmp_path):
    sf = file_sf(tmp_path)
    b = _started(sf, tmp_path)
    _spend(b, 10)
    (Path(tmp_path) / "cost_watermark.json").unlink()
    b2 = tracker(sf, tmp_path)
    assert b2.startup_check(NOW)
    ok, msg = b2.unlock_recovery(NOW)
    assert not ok and RECOVERY in b2.locks(NOW) and "콘솔" in msg
    ok, _ = b2.unlock_recovery(NOW, amounts=(2_000, 30_000, 90_000))
    assert ok and RECOVERY not in b2.locks(NOW)
    sums = b2.spend_krw(NOW)
    assert (sums["day"], sums["month"], sums["total"]) == (pytest.approx(2_000), pytest.approx(30_000),
                                                         pytest.approx(90_000))
    with sf() as s:
        audit = get_kv(s, AUDIT_KEY)
    assert audit and audit[-1]["amounts"] == [2000, 30000, 90000]


def test_r3_a_record_of_another_database_is_not_trusted(tmp_path):
    a = _started(file_sf(tmp_path, "a.db"), tmp_path)
    _spend(a, 4_000)
    b = tracker(file_sf(tmp_path, "b.db"), tmp_path)
    assert b.startup_check(NOW)
    ok, _ = b.unlock_recovery(NOW)
    assert not ok and RECOVERY in b.locks(NOW)


def test_r3_console_amounts_only_ever_raise_the_sums(tmp_path):
    b = _started(file_sf(tmp_path), tmp_path)
    _spend(b, 3_000)
    b.set_lock(RECOVERY, "x")
    ok, _ = b.unlock_recovery(NOW, amounts=(100, 100, 100))
    assert ok and b.spend_krw(NOW)["total"] == pytest.approx(3_000)


# ------------------------------------------------------------------ R4 / C39: every restart locks paid calls
def test_r4_every_restart_locks_paid_calls_until_confirmed(tmp_path):
    sf = file_sf(tmp_path)
    b = tracker(sf, tmp_path, paid_seats=["s"])
    b.startup_check(NOW)
    assert RESTART in b.locks(NOW)
    p = paid()
    with pytest.raises(LLMError):
        LLMRouter({"s": [p]}, b).complete("s", _paid_req(), NOW)
    assert p.calls == []
    assert LLMRouter({"s": [free()]}, b).complete("s", req(), NOW).text == "f"   # verified free goes on
    assert b.buy_block_reason(NOW) is None                                         # trading goes on
    b.clear_lock(RESTART)
    assert LLMRouter({"s": [paid()]}, b).complete("s", _paid_req(), NOW).text == "p"
    b2 = tracker(sf, tmp_path, paid_seats=["s"])        # e.g. a whole restore of an hour-old snapshot
    b2.startup_check(NOW + timedelta(hours=1))
    assert RESTART in b2.locks(NOW)


def test_r4_recovery_unlock_also_confirms_the_restart(tmp_path):
    b = tracker(file_sf(tmp_path), tmp_path)
    b.startup_check(NOW)
    b.set_lock(RECOVERY, "x")
    b.unlock_recovery(NOW)
    assert b.locks(NOW) == {}


# ------------------------------------------------------------------ R5: usage the bot cannot read
def test_r5_missing_usage_keeps_the_reservation(tmp_path):
    from types import SimpleNamespace
    from stockbot.llm.providers import OpenAICompatClient
    sf = file_sf(tmp_path)
    b = tracker(sf, paid_seats=["s"])
    c = OpenAICompatClient.__new__(OpenAICompatClient)
    c.provider, c.model, c.is_free, c.supports_image = "openai", "gpt-5-mini", False, False
    response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="answer"),
                                                        finish_reason="stop")], usage=None)
    c._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: response)))
    assert LLMRouter({"s": [c]}, b).complete("s", _paid_req(), NOW).text == "answer"
    (row,) = rows(sf)
    assert row.state == "uncertain" and b.spend_krw(NOW)["total"] == pytest.approx(row.reserved_krw)
    assert row.reserved_krw > 0


def test_r5_explicit_zero_usage_settles_at_zero(session_factory):
    b = tracker(session_factory, paid_seats=["s"])
    c = paid()
    c.complete = lambda r: LLMResponse(text="ok", provider="openai", model="gpt-5-mini", input_tokens=0,
                                       output_tokens=0)
    LLMRouter({"s": [c]}, b).complete("s", _paid_req(), NOW)
    (row,) = rows(session_factory)
    assert row.state == "settled" and row.cost_krw == 0


def test_r5_a_billed_refusal_is_settled_then_the_next_provider_runs(session_factory):
    b = tracker(session_factory, paid_seats=["s"])
    refuse = ScriptedClient([LLMBilledFailure("refusal", input_tokens=100, output_tokens=20)], is_free=False,
                            provider="anthropic", model="claude-sonnet-5-5")
    assert LLMRouter({"s": [refuse, paid()]}, b).complete("s", _paid_req(), NOW).text == "p"
    first = rows(session_factory)[0]
    assert first.state == "settled" and first.cost_usd == pytest.approx((100 * 2 + 20 * 10) / 1_000_000)


def test_r5_anthropic_refusal_carries_its_usage():
    from types import SimpleNamespace
    from stockbot.llm.providers import AnthropicClient
    c = AnthropicClient("k", "claude-sonnet-5-5")
    msg = SimpleNamespace(stop_reason="refusal", content=[], usage=SimpleNamespace(input_tokens=7, output_tokens=3),
                          id="m", model="claude-sonnet-5-5")
    c._client.beta.messages.create = lambda **kw: msg
    with pytest.raises(LLMBilledFailure) as ei:
        c.complete(_paid_req())
    assert (ei.value.input_tokens, ei.value.output_tokens) == (7, 3)


# ------------------------------------------------------------------ the model that actually answered
def test_served_model_with_another_price_is_billed_at_that_price(session_factory):
    b = tracker(session_factory, paid_seats=["s"])
    c = paid(model="claude-haiku-5-5", provider="anthropic")
    c.complete = lambda r: LLMResponse(text="ok", provider="anthropic", model="claude-haiku-5-5", input_tokens=1000,
                                       output_tokens=100, meta={"model": "claude-sonnet-5-5"})
    LLMRouter({"s": [c]}, b).complete("s", _paid_req(), NOW)
    assert rows(session_factory)[0].cost_usd == pytest.approx((1000 * 2 + 100 * 10) / 1_000_000)


def test_served_model_without_a_price_stays_uncertain(session_factory):
    b = tracker(session_factory, paid_seats=["s"])
    c = paid()
    c.complete = lambda r: LLMResponse(text="ok", provider="openai", model="gpt-5-mini", input_tokens=10,
                                       output_tokens=5, meta={"model": "gpt-9-secret"})
    LLMRouter({"s": [c]}, b).complete("s", _paid_req(), NOW)
    assert rows(session_factory)[0].state == "uncertain"


def test_served_model_snapshot_name_counts_as_the_same_model(session_factory):
    b = tracker(session_factory, paid_seats=["s"])
    c = paid()
    c.complete = lambda r: LLMResponse(text="ok", provider="openai", model="gpt-5-mini", input_tokens=10,
                                       output_tokens=5, meta={"model": "gpt-5-mini-2026-08-07"})
    LLMRouter({"s": [c]}, b).complete("s", _paid_req(), NOW)
    assert rows(session_factory)[0].state == "settled"


# ------------------------------------------------------------------ C39: unverified free = paid, key-bound
def test_unverified_free_key_is_treated_as_paid(session_factory):
    b = tracker(session_factory, free_verified={})
    g = free(provider="gemini", model="gemini-2.5-flash-lite")
    with pytest.raises(LLMError):
        LLMRouter({"s": [g]}, b).complete("s", req(), NOW)          # no paid seat: not called at all
    assert g.calls == []


def test_unverified_gemini_is_not_called_at_a_cost_even_for_a_paid_seat(session_factory):
    """Gemini output (thinking) is not proven to stay under max_tokens: no worst case, so no paid call."""
    b = tracker(session_factory, free_verified={}, paid_seats=["s"])
    g = free(provider="gemini", model="gemini-2.5-flash-lite")
    with pytest.raises(LLMError):
        LLMRouter({"s": [g]}, b).complete("s", req(), NOW)
    assert g.calls == []


def test_free_verification_is_bound_to_the_key(session_factory):
    ok = {"gemini": {"until": "2027-03-01T00:00:00+00:00", "evidence": "x", "key_id": key_id("KEY-A")}}
    b = tracker(session_factory, free_verified=ok)
    g = free(provider="gemini", model="gemini-2.5-flash-lite")
    g.key_id = key_id("KEY-A")
    assert b.free_status(g, NOW) == "FREE_VERIFIED"
    g.key_id = key_id("KEY-B")                                       # the key was replaced
    assert b.free_status(g, NOW) == "UNKNOWN"
    legacy = tracker(session_factory, free_verified={"gemini": {"until": "2027-03-01T00:00:00+00:00",
                                                                "evidence": "x"}})
    g.key_id = key_id("KEY-A")
    assert legacy.free_status(g, NOW) == "UNKNOWN"                   # a record without a key id: verify again


# ------------------------------------------------------------------ bounds and prices
def test_input_bound_is_the_utf8_byte_count():
    assert input_token_bound("시스템", "가나다 abc") == (len("시스템".encode()) + len("가나다 abc".encode())
                                                      + MESSAGE_OVERHEAD)


def test_image_bound_from_the_png_size_and_an_unreadable_image_blocks(session_factory):
    ihdr = struct.pack(">IIBBBBB", 1600, 900, 8, 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + struct.pack(">I", zlib.crc32(b"IHDR" + ihdr))
    assert image_token_bound(png) == -(-1600 * 900 // 256) + 1000
    b = tracker(session_factory, paid_seats=["s"])
    c = paid()
    with pytest.raises(LLMError):
        LLMRouter({"s": [c]}, b).complete("s", req(image_png=b"not a png"), NOW)
    assert c.calls == []


def test_prices_follow_the_official_pages():
    assert list_price("gemini-2.5-flash") == list_price("gemini-3.5-flash-lite") == (0.30, 2.50)
    assert list_price("llama-3.3-70b-versatile") is None              # shut down, no published price
