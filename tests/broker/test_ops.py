"""Operator tools for the KIS broker (Task 8): /kischeck, the /status KIS lines, the 1-share round trip,
/orders + /resolve, /resetloss, duplicate Telegram updates, stop-loss notices on the live account and the
secret-leak sweep."""
import gzip
import logging
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient
from kis_fake import (
    BALANCE_PATH, CANCEL_PATH, CCNL_PATH, ORDER_PATH, PRESENT_PATH, QUOTE_PATH, FakeKis, balance_body, ccnl_body,
    ccnl_row, order_body, present_balance_body, quote_body,
)
from pipe_fakes import make_deps
from sqlalchemy import select

import stockbot.orders_store as orders_store
from stockbot.backup.snapshot import make_snapshot
from stockbot.broker.kis import KisBroker, odno_of
from stockbot.broker.kis_client import KisClient, KisError
from stockbot.broker.live_gate import LiveGate, daily_loss_guard
from stockbot.broker.ops import kis_status_lines, reset_loss, resolve_order, roundtrip
from stockbot.broker.switching import SwitchingBroker
from stockbot.config import Settings
from stockbot.market_calendar import trading_session
from stockbot.models import OrderRow
from stockbot.pipeline.daily import DailyCycle
from stockbot.pipeline.stop_alerts import notify_stop_loss_updates
from stockbot.risk.rules import OrderIntent
from stockbot.secrets_filter import install_log_filter, register_secret
from stockbot.settings_store import get_kv, set_kv
from stockbot.telegram.bot import TelegramPoller
from stockbot.telegram.commands import CommandService, Reply
from stockbot.web.app import create_app

UTC = timezone.utc
SESSION = date(2026, 12, 1)                    # Tue
SESS = trading_session(SESSION)                # open 14:30 UTC, close 21:00 UTC
NOW = SESS.open_kst + timedelta(hours=1)       # market open; 00:30 KST on 2026-12-02
ODT = "20261202"
OLD = datetime(2020, 1, 1, tzinfo=UTC)
LIVE_KEY = "LIVEKEY-ops-1234567890"
LIVE_SECRET = "LIVESECRET-ops-1234567890"
MOCK_KEY = "MOCKKEY-ops-1234567890"
MOCK_SECRET = "MOCKSECRET-ops-1234567890"


class FrozenDT(datetime):
    """orders_store stamps created_at with the wall clock; pin it to the test clock."""
    value = NOW

    @classmethod
    def now(cls, tz=None):
        v = cls.value
        return v.astimezone(tz) if tz else v.astimezone(UTC).replace(tzinfo=None)


@pytest.fixture(autouse=True)
def frozen_rows(monkeypatch):
    FrozenDT.value = NOW
    monkeypatch.setattr(orders_store, "datetime", FrozenDT)


class Clock:
    """One clock for the fake server, the KIS client (float), the broker (datetime) and the round trip."""

    def __init__(self, t: datetime):
        self.t = t
        self.waits: list[float] = []

    def __call__(self) -> float:
        return self.t.timestamp()

    def now(self) -> datetime:
        return self.t

    def wait(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.t += timedelta(seconds=seconds)


def live_settings(**over) -> Settings:
    kw = dict(_env_file=None, web_password="pw", pin="1234", secret_key="k", telegram_chat_ids=[111],
              live_trading_enabled=True, live_max_order_usd=100, live_max_daily_buy_usd=200,
              live_max_daily_loss_usd=30)
    kw.update(over)
    return Settings(**kw)


def kv(d, key, value):
    with d.session_factory() as s:
        set_kv(s, key, value)
        s.commit()


def read_kv(d, key, default=None):
    with d.session_factory() as s:
        return get_kv(s, key, default)


def fake_kis(clock, quote="50.00", holdings=(), cash="512.30") -> FakeKis:
    fake = FakeKis(now=clock)
    fake.set("GET", QUOTE_PATH, body=quote_body(last=quote, base=quote))
    fake.set("GET", BALANCE_PATH, body=balance_body(list(holdings)))
    fake.set("GET", PRESENT_PATH, body=present_balance_body(cash))
    # every order gets its own number: 0000101, 0000102, ...
    fake.set("POST", ORDER_PATH, handler=lambda call: (200, order_body(f"00001{len(fake.calls_to(ORDER_PATH)):02d}"), {}))
    fake.set("POST", CANCEL_PATH, body=order_body("0000999"))
    fake.set("GET", CCNL_PATH, body=ccnl_body([]))
    return fake


def sent_orders(fake) -> list[tuple[str, str, int]]:
    """(odno, side, qty) of every order POST, in order."""
    out = []
    for k, c in enumerate(fake.calls_to(ORDER_PATH), start=1):
        out.append((f"00001{k:02d}", "sell" if c.body["SLL_TYPE"] == "00" else "buy", int(c.body["ORD_QTY"])))
    return out


def ccnl_from_sent(fake, *, buy=True, sell=True, price="50.00", cancel_clears=True):
    """ccnl built from what was actually sent: orders fill at once (or stay open); a cancel clears the rest."""
    def handler(call):
        cancelled = {c.body["ORGN_ODNO"] for c in fake.calls_to(CANCEL_PATH)}
        rows = []
        for odno, side, qty in sent_orders(fake):
            done = buy if side == "buy" else sell
            filled = qty if done else 0
            rem = 0 if done or (cancel_clears and odno in cancelled) else qty - filled
            rows.append(ccnl_row(odno, side=side, ord_qty=qty, filled=filled, price=price if filled else "0",
                                 remaining=rem, ord_dt=ODT))
        return 200, ccnl_body(rows), {}

    fake.set("GET", CCNL_PATH, handler=handler)


def holdings_after_buy(fake, ticker="AAPL"):
    """The KIS balance shows the share once a buy was sent (and not yet sold)."""
    def handler(call):
        sides = [side for _, side, _ in sent_orders(fake)]
        n = sides.count("buy") - sides.count("sell")
        return 200, balance_body([(ticker, n, "50.0", "50.00")] if n > 0 else []), {}

    fake.set("GET", BALANCE_PATH, handler=handler)


def kis_broker(d, fake, clock, env="mock", name=None) -> KisBroker:
    key, secret = (MOCK_KEY, MOCK_SECRET) if env == "mock" else (LIVE_KEY, LIVE_SECRET)
    client = KisClient(env, key, secret, "50012345-01", client=httpx.Client(transport=fake.transport),
                       clock=clock, sleep=lambda s: None)
    return KisBroker(client, d.session_factory, d.notifier, name or f"kis_{env}", now_fn=clock.now)


def mock_setup(settings=None, **fk):
    d = make_deps()
    d.settings = settings or live_settings()
    clock = Clock(NOW)
    fake = fake_kis(clock, **fk)
    return d, kis_broker(d, fake, clock, "mock"), fake, clock


def live_setup(mode="real", settings=None, check_at=None, **fk):
    d = make_deps()
    d.settings = settings or live_settings()
    clock = Clock(NOW)
    fake = fake_kis(clock, **fk)
    live = kis_broker(d, fake, clock, "live", "kis_live")
    gate = LiveGate(d.settings, d.session_factory, d.runtime, clock.now)
    sw = SwitchingBroker(d.broker, live, gate, d.runtime, d.settings, d.session_factory, notifier=d.notifier)
    d.broker = sw
    d.executor.broker = sw
    d.real_broker = live
    d.live_gate = gate
    cfg = d.runtime()
    cfg.mode.broker = mode
    d.save_runtime(cfg)
    kv(d, "kis_check_ok", {"env": "kis_live", "at": (check_at or NOW - timedelta(hours=1)).isoformat()})
    kv(d, "live_since", OLD.isoformat())
    return d, sw, fake, clock


def rows(d) -> list[OrderRow]:
    with d.session_factory() as s:
        return list(s.execute(select(OrderRow).order_by(OrderRow.id)).scalars())


def row(d, oid) -> OrderRow:
    with d.session_factory() as s:
        return s.get(OrderRow, oid)


def add_row(d, status, *, broker="kis_live", ticker="AAPL", side="buy", qty=1, kind="new_buy", limit=50.25,
            message=None, fill_qty=0, fill_price=None, created=NOW) -> int:
    with d.session_factory() as s:
        r = OrderRow(idempotency_key=f"t:{status}:{broker}:{ticker}:{side}:{qty}:{message}:{created.isoformat()}",
                     ticker=ticker, side=side, qty=qty, kind=kind, limit_price=limit, status=status, broker=broker,
                     message=message, fill_qty=fill_qty, fill_price=fill_price, reason="t",
                     created_at=created.astimezone(UTC).replace(tzinfo=None))
        s.add(r)
        s.commit()
        return r.id


def texts(d, word) -> list[str]:
    return [m.text for m in d.notifier.messages if word in m.text]


def ask(svc, text, now=NOW) -> str:
    r = svc.handle_text(111, text, now)
    return r.text if r else ""


# ------------------------------------------------------------------ /kischeck
def test_kischeck_command_reports_ok():
    d, kis, fake, clock = mock_setup()
    d.real_broker = kis
    svc = CommandService(d, d.settings)
    text = ask(svc, "/kischeck")
    assert "PIN" not in text                                   # read-only: no PIN
    assert "통과" in text and "토큰 OK" in text and "AAPL 시세" in text and "$512.30" in text
    assert read_kv(d, "kis_check_ok")["env"] == "kis_mock"
    assert [c for c in fake.calls if c.method == "POST"] == []


def test_kischeck_without_kis_configured():
    d = make_deps()
    svc = CommandService(d, d.settings)
    text = ask(svc, "/kischeck")
    assert "설정되지 않았" in text and "STOCKBOT_KIS_LIVE" in text
    assert read_kv(d, "kis_check_ok") is None


def test_kischeck_failure_is_reported_without_secrets():
    d, kis, fake, clock = mock_setup()
    fake.token_fails = True
    d.real_broker = kis
    text = ask(CommandService(d, d.settings), "/kischeck")
    assert "실패" in text
    assert MOCK_KEY not in text and MOCK_SECRET not in text
    assert read_kv(d, "kis_check_ok") is None


# ------------------------------------------------------------------ /status
def test_status_shows_gate_reasons():
    d, sw, fake, clock = live_setup(mode="paper", settings=live_settings(live_trading_enabled=False))
    text = ask(CommandService(d, d.settings), "/status")
    assert "STOCKBOT_LIVE_TRADING_ENABLED 꺼짐" in text
    assert "실전 모드 아님" in text and "계좌 동기화 전" in text
    assert "연결 테스트" in text and "1시간" in text
    assert "$100" in text and "$200" in text and "$30" in text


def test_status_kis_lines_open_gate_and_missing_setup():
    d, sw, fake, clock = live_setup()
    assert sw.sync(NOW)
    lines = "\n".join(kis_status_lines(d, NOW))
    assert "열림" in lines and "켜짐" in lines
    bare = make_deps()
    lines = "\n".join(kis_status_lines(bare, NOW))
    assert "미설정" in lines and "STOCKBOT_LIVE_MAX_ORDER_USD" in lines and "기록 없음" in lines


# ------------------------------------------------------------------ round trip
def test_roundtrip_buys_then_sells_one_share():
    d, kis, fake, clock = mock_setup(holdings=[("AAPL", 1, "50.0", "50.00")])
    ccnl_from_sent(fake)
    out = roundtrip(d, "AAPL", "mock", clock.now, clock.wait, kis=kis)
    assert out.ok, out
    assert [(side, qty) for _, side, qty in sent_orders(fake)] == [("buy", 1), ("sell", 1)]
    got = rows(d)
    assert [(r.side, r.kind, r.status, r.fill_qty, r.broker) for r in got] == [
        ("buy", "new_buy", "filled", 1, "kis_mock"), ("sell", "sell", "filled", 1, "kis_mock")]
    joined = "\n".join(out)
    assert "매수 체결" in joined and "매도 체결" in joined


def test_roundtrip_timeout_cancels():
    d, kis, fake, clock = mock_setup(holdings=[("AAPL", 1, "50.0", "50.00")])
    ccnl_from_sent(fake, buy=False)                            # the buy never fills
    out = roundtrip(d, "AAPL", "mock", clock.now, clock.wait, timeout_s=60, kis=kis)
    assert not out.ok
    assert len(fake.calls_to(CANCEL_PATH)) == 1
    assert [side for _, side, _ in sent_orders(fake)] == ["buy"]   # no sell
    assert rows(d)[0].status == "expired" and not rows(d)[0].fill_qty
    assert "취소" in "\n".join(out)
    assert sum(clock.waits) <= 60 + 300                         # bounded wait


def test_roundtrip_sells_only_filled_qty():
    d, kis, fake, clock = mock_setup(holdings=[("AAPL", 1, "50.0", "50.00")])
    ccnl_from_sent(fake, buy=False, cancel_clears=False)       # buy times out, cancel never confirmed
    out = roundtrip(d, "AAPL", "mock", clock.now, clock.wait, timeout_s=60, kis=kis)
    assert not out.ok
    assert len(fake.calls_to(CANCEL_PATH)) == 1
    assert [side for _, side, _ in sent_orders(fake)] == ["buy"]   # 0 filled -> no sell sent
    assert "/orders" in "\n".join(out)                          # left for the operator


def test_roundtrip_respects_limits():
    d, kis, fake, clock = mock_setup(quote="150.00")            # 1 share x $150.75 > max order $100
    out = roundtrip(d, "AAPL", "mock", clock.now, clock.wait, kis=kis)
    assert not out.ok and "$100" in "\n".join(out)
    assert fake.calls_to(ORDER_PATH) == []
    d, sw, fake, clock = live_setup(quote="150.00")
    out = roundtrip(d, "AAPL", "live", clock.now, clock.wait)
    assert not out.ok and "$100" in "\n".join(out)
    assert fake.calls_to(ORDER_PATH) == []


def test_roundtrip_mock_refuses_incomplete_limits():
    d, kis, fake, clock = mock_setup(settings=live_settings(live_max_daily_loss_usd=None))
    out = roundtrip(d, "AAPL", "mock", clock.now, clock.wait, kis=kis)
    assert not out.ok and "STOCKBOT_LIVE_MAX_DAILY_LOSS_USD" in "\n".join(out)
    assert fake.calls == [] and rows(d) == []


def test_roundtrip_market_closed_sends_nothing():
    d, kis, fake, clock = mock_setup()
    clock.t = SESS.close_kst + timedelta(hours=2)
    out = roundtrip(d, "AAPL", "mock", clock.now, clock.wait, kis=kis)
    assert not out.ok and "장" in "\n".join(out)
    assert fake.calls_to(ORDER_PATH) == []


def test_roundtrip_live_refuses_when_gate_closed():
    d, sw, fake, clock = live_setup(settings=live_settings(live_trading_enabled=False))
    out = roundtrip(d, "AAPL", "live", clock.now, clock.wait)
    assert not out.ok and "STOCKBOT_LIVE_TRADING_ENABLED" in "\n".join(out)
    assert fake.calls_to(ORDER_PATH) == [] and rows(d) == []
    d, sw, fake, clock = live_setup(mode="paper")
    out = roundtrip(d, "AAPL", "live", clock.now, clock.wait)
    assert not out.ok and "실전 모드 아님" in "\n".join(out)
    assert fake.calls_to(ORDER_PATH) == []


def test_roundtrip_live_goes_through_the_switching_broker():
    d, sw, fake, clock = live_setup()
    holdings_after_buy(fake)
    ccnl_from_sent(fake)
    out = roundtrip(d, "AAPL", "live", clock.now, clock.wait)
    assert out.ok, out
    assert [(r.side, r.status, r.broker) for r in rows(d)] == [("buy", "filled", "kis_live"),
                                                               ("sell", "filled", "kis_live")]
    assert sw.gate.synced                                       # synced like the bot before ordering


def test_roundtrip_live_paused_refuses_buy():
    d, sw, fake, clock = live_setup()
    from stockbot.telegram.commands import set_paused

    set_paused(d, True, "x")
    out = roundtrip(d, "AAPL", "live", clock.now, clock.wait)
    assert not out.ok and "일시정지" in "\n".join(out)
    assert fake.calls_to(ORDER_PATH) == []


# ------------------------------------------------------------------ command line
def test_cli_roundtrip_and_check_exit_codes(monkeypatch, capsys):
    import stockbot.__main__ as cli
    import stockbot.broker.ops as ops

    d, sw, fake, clock = live_setup()
    monkeypatch.setattr(cli, "_kis_deps", lambda: d)
    seen = {}

    def fake_roundtrip(deps, ticker, env, now_fn, wait_fn, timeout_s=600, **kw):
        seen.update(ticker=ticker, env=env)
        out = ops.RoundtripLines(["done"])
        out.ok = env == "mock"
        return out

    monkeypatch.setattr(ops, "roundtrip", fake_roundtrip)
    assert cli.main(["--kis-roundtrip", "AAPL"]) == 0 and seen == {"ticker": "AAPL", "env": "mock"}
    assert cli.main(["--kis-roundtrip", "AAPL", "--kis-env", "live"]) == 1
    assert cli.main(["--kis-check", "--kis-env", "live"]) == 0      # the fake live account answers
    assert "통과" in capsys.readouterr().out
    d.real_broker = None
    assert cli.main(["--kis-check", "--kis-env", "live"]) == 1


def test_mock_check_keeps_a_stored_live_pass():
    from stockbot.broker.ops import kis_check

    d, kis, fake, clock = mock_setup()
    live_pass = {"env": "kis_live", "at": (NOW - timedelta(hours=2)).isoformat()}
    kv(d, "kis_check_ok", live_pass)
    ok, lines = kis_check(d, "mock", NOW, kis=kis)
    assert ok and "kis_mock" in lines[0]
    assert read_kv(d, "kis_check_ok") == live_pass             # a mock pass never closes the live gate


def test_empty_env_values_count_as_unset(monkeypatch):
    for k, v in {"STOCKBOT_WEB_PASSWORD": "pw", "STOCKBOT_PIN": "1234", "STOCKBOT_SECRET_KEY": "k",
                 "STOCKBOT_LIVE_TRADING_ENABLED": "", "STOCKBOT_LIVE_MAX_ORDER_USD": "",
                 "STOCKBOT_KIS_LIVE_APP_KEY": "", "STOCKBOT_PRUNE_LLM_CACHE_DAYS": ""}.items():
        monkeypatch.setenv(k, v)
    s = Settings(_env_file=None)
    assert s.live_trading_enabled is False and s.live_max_order_usd is None and s.kis_live_app_key is None
    monkeypatch.setenv("STOCKBOT_WEB_PASSWORD", "")
    with pytest.raises(Exception):
        Settings(_env_file=None)                               # a required secret may never be blank


# ------------------------------------------------------------------ Telegram duplicates
class CountingSvc:
    def __init__(self):
        self.calls = []

    def handle_text(self, chat, text, now):
        self.calls.append((chat, text))
        return Reply("ok")

    def handle_callback(self, chat, data, now):
        self.calls.append((chat, data))
        return None


def _bot_client(batches):
    def handler(req: httpx.Request):
        if req.url.path.endswith("/getUpdates"):
            return httpx.Response(200, json={"ok": True, "result": batches.pop(0) if batches else []})
        return httpx.Response(200, json={"ok": True, "result": {}})

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_duplicate_telegram_update_handled_once():
    upd = {"update_id": 7, "message": {"chat": {"id": 111}, "text": "/pause"}}
    svc = CountingSvc()
    p = TelegramPoller("TOKEN", svc, client=_bot_client([[upd], [upd]]))
    p.poll_once()
    p.poll_once()
    assert svc.calls == [(111, "/pause")]
    assert p.offset == 8


def test_duplicate_update_in_one_batch():
    upd = {"update_id": 7, "message": {"chat": {"id": 111}, "text": "/pause"}}
    svc = CountingSvc()
    TelegramPoller("TOKEN", svc, client=_bot_client([[upd, dict(upd)]])).poll_once()
    assert svc.calls == [(111, "/pause")]


def test_update_id_reset_after_a_quiet_week_is_handled():
    """Telegram picks a random next update_id after >= 1 week without updates: a lower id that was never seen
    is a new update (e.g. /stop from the barracks), not a duplicate."""

    class Store:
        saved = 1000

        def load(self):
            return self.saved

        def save(self, v):
            self.saved = v

    upd = {"update_id": 7, "message": {"chat": {"id": 111}, "text": "/stop"}}
    store, svc = Store(), CountingSvc()
    p = TelegramPoller("TOKEN", svc, client=_bot_client([[upd], [upd]]), offset_store=store)
    p.poll_once()
    assert svc.calls == [(111, "/stop")]
    assert p.offset == 8 and store.saved == 8                  # the new sequence continues from here
    p.poll_once()                                              # the same update again: dropped
    assert svc.calls == [(111, "/stop")]


def test_seen_update_ids_are_bounded():
    svc = CountingSvc()
    batch = [{"update_id": k, "message": {"chat": {"id": 111}, "text": "/status"}} for k in range(1, 1201)]
    p = TelegramPoller("TOKEN", svc, client=_bot_client([batch]))
    p.poll_once()
    assert len(svc.calls) == 1200 and len(p._seen) <= 1000


# ------------------------------------------------------------------ /orders and /resolve
def test_orders_lists_unresolved_kis_rows():
    d, sw, fake, clock = live_setup()
    a = add_row(d, "unknown", message="SENT=2026-12-01T15:30:00+00:00", created=NOW - timedelta(hours=3))
    b = add_row(d, "open", ticker="MSFT", message=f"ODNO=0000777;ODT={ODT}", created=NOW - timedelta(hours=3))
    c = add_row(d, "cancelling", broker="kis_mock", ticker="NVDA", side="sell", message=f"ODNO=0000888;ODT={ODT}")
    done = add_row(d, "filled", ticker="TSLA", message=f"ODNO=0000555;ODT={ODT}")
    paper = add_row(d, "open", broker="paper", ticker="AMZN")
    text = ask(CommandService(d, d.settings), "/orders", NOW)
    assert "PIN" not in text.split("\n")[0]
    lines = text.split("\n")
    by_id = {oid: next((ln for ln in lines if ln.startswith(f"#{oid} ")), "") for oid in (a, b, c, done, paper)}
    assert "AAPL" in by_id[a] and "매수" in by_id[a] and "1주" in by_id[a] and "$50.25" in by_id[a]
    assert "unknown" in by_id[a] and "3시간" in by_id[a]
    assert "0000777" in by_id[b] and ODT in by_id[b] and "open" in by_id[b]
    assert "NVDA" in by_id[c] and "매도" in by_id[c] and "cancelling" in by_id[c]
    assert by_id[done] == "" and by_id[paper] == ""
    assert "/resolve" in text


def test_orders_when_nothing_is_stuck():
    d = make_deps()
    assert "없습니다" in ask(CommandService(d, d.settings), "/orders")


def test_resolve_cancelled_needs_pin_and_sends_nothing():
    d, sw, fake, clock = live_setup()
    oid = add_row(d, "unknown", message="SENT=2026-12-01T15:30:00+00:00")
    svc = CommandService(d, d.settings)
    n_calls = len(fake.calls)
    assert "PIN" in ask(svc, f"/resolve {oid} cancelled")
    assert ask(svc, "0000").startswith("PIN이 틀렸")
    assert row(d, oid).status == "unknown"
    ask(svc, f"/resolve {oid} cancelled")
    text = ask(svc, "1234")
    r = row(d, oid)
    assert r.status == "rejected" and "수동 확인: 미체결/미접수 (사용자)" in r.message
    assert (r.fill_qty or 0) == 0 and r.fill_price is None
    assert f"#{oid}" in text and "정리" in text
    assert len(fake.calls) == n_calls and fake.token_issues == 0   # nothing sent to KIS


def test_resolve_filled_records_the_fill():
    d, sw, fake, clock = live_setup()
    full = add_row(d, "open", qty=3, message=f"ODNO=0000777;ODT={ODT}")
    part = add_row(d, "unknown", qty=3, ticker="MSFT", message="SENT=2026-12-01T15:30:00+00:00")
    sell = add_row(d, "open", side="sell", kind="sell", ticker="NVDA", qty=2,
                   message=f"ODNO=0000778;ODT={ODT};AVG=40.0")
    svc = CommandService(d, d.settings)
    ask(svc, f"/resolve {full} filled 3 50.5")
    assert "체결" in ask(svc, "1234")
    r = row(d, full)
    assert r.status == "filled" and r.fill_qty == 3 and r.fill_price == 50.5 and r.filled_at is not None
    assert odno_of(r) == "0000777"                             # still linked: sync keeps knowing this order
    ask(svc, f"/resolve {part} filled 1 51")
    ask(svc, "1234")
    r = row(d, part)
    assert r.status == "expired" and r.fill_qty == 1 and r.fill_price == 51.0
    assert "수동 확인" in r.message
    ok, _ = resolve_order(d, sell, "filled", NOW, qty=2, price=45.0)
    assert ok and row(d, sell).realized_pnl == pytest.approx(10.0)
    assert fake.calls == []


@pytest.mark.parametrize("cmd", ["filled 0 50", "filled 4 50", "filled 1 0", "filled 1 -2", "filled x 50",
                                 "filled 1 nan", "maybe", ""])
def test_resolve_rejects_bad_arguments(cmd):
    d, sw, fake, clock = live_setup()
    oid = add_row(d, "unknown", qty=3, message="SENT=2026-12-01T15:30:00+00:00")
    svc = CommandService(d, d.settings)
    text = ask(svc, f"/resolve {oid} {cmd}".strip())
    if "PIN" in text:                                          # format ok, the range check runs after the PIN
        text = ask(svc, "1234")
    assert row(d, oid).status == "unknown", text
    assert "사용법" in text or "수량" in text or "가격" in text


def test_resolve_refuses_rows_it_may_not_touch():
    d, sw, fake, clock = live_setup()
    paper = add_row(d, "open", broker="paper")
    done = add_row(d, "filled", message=f"ODNO=0000555;ODT={ODT}", fill_qty=1, fill_price=50.0)
    staged = add_row(d, "staged", broker="")
    part = add_row(d, "unknown", qty=3, fill_qty=1, fill_price=50.0, message=f"ODNO=0000556;ODT={ODT}")
    for oid in (paper, done, staged):
        ok, text = resolve_order(d, oid, "cancelled", NOW)
        assert not ok and text
    ok, text = resolve_order(d, 99999, "cancelled", NOW)
    assert not ok and "없" in text
    ok, text = resolve_order(d, part, "cancelled", NOW)        # a recorded fill cannot be "not executed"
    assert not ok and row(d, part).status == "unknown"
    ok, text = resolve_order(d, part, "filled", NOW, qty=1, price=50.0)
    assert ok and row(d, part).status == "expired"
    assert [r.status for r in rows(d)][:3] == ["open", "filled", "staged"]
    svc = CommandService(d, d.settings)
    assert "PIN" not in ask(svc, f"/resolve {done} cancelled")  # refused before asking for the PIN


def test_resolve_unblocks_the_ticker():
    d, sw, fake, clock = live_setup()
    assert sw.sync(NOW)
    oid = add_row(d, "unknown", message="SENT=2026-12-01T15:30:00+00:00")
    buy = OrderIntent(ticker="AAPL", side="buy", qty=1, kind="new_buy", reason="t", idempotency_key="b1")
    assert sw.place(buy, NOW).guard == "KIS_UNKNOWN_PENDING"
    assert resolve_order(d, oid, "cancelled", NOW)[0]
    assert sw.place(buy.model_copy(update={"idempotency_key": "b2"}), NOW).status == "open"


def test_resolved_fill_stays_known_to_the_account_sync():
    d, sw, fake, clock = live_setup(holdings=[("AAPL", 1, "50.0", "50.00")])
    oid = add_row(d, "unknown", message=f"ODNO=0000777;ODT={ODT}")
    fake.set("GET", CCNL_PATH, body=ccnl_body([ccnl_row("0000777", ord_qty=1, filled=1, price="50.00",
                                                       ord_dt=ODT)]))
    assert resolve_order(d, oid, "filled", NOW, qty=1, price=50.0)[0]
    assert sw.sync(NOW)
    assert not d.runtime().mode.paused                         # neither the holding nor the order is foreign


def test_web_resolve_requires_login_and_pin():
    d, sw, fake, clock = live_setup()
    oid = add_row(d, "unknown", message="SENT=2026-12-01T15:30:00+00:00")
    c = TestClient(create_app(d, d.settings, static_dir=None, now_fn=lambda: NOW))
    assert c.post(f"/api/orders/{oid}/resolve", json={"action": "cancelled", "pin": "1234"}).status_code == 401
    assert c.post("/api/login", json={"password": "pw"}).status_code == 200
    assert c.post(f"/api/orders/{oid}/resolve", json={"action": "cancelled"}).status_code == 403
    assert c.post(f"/api/orders/{oid}/resolve", json={"action": "cancelled", "pin": "0000"}).status_code == 403
    assert row(d, oid).status == "unknown"
    res = c.post(f"/api/orders/{oid}/resolve", json={"action": "filled", "qty": 5, "price": 50, "pin": "1234"})
    assert res.status_code == 409 and row(d, oid).status == "unknown"
    res = c.post(f"/api/orders/{oid}/resolve", json={"action": "cancelled", "pin": "1234"})
    assert res.status_code == 200 and row(d, oid).status == "rejected"
    assert texts(d, f"#{oid}")                                 # confirmation reaches Telegram too
    assert fake.calls == []


# ------------------------------------------------------------------ /resetloss
def test_resetloss_clears_a_stuck_baseline():
    d, sw, fake, clock = live_setup()
    kv(d, "kis_day_start", {"date": "2026-12-01", "equity": "garbage"})
    kv(d, "kis_day_loss_alerted", "2026-12-01")
    kv(d, "kis_day_loss_repause_noted", "2026-12-01")
    assert daily_loss_guard(d, sw.live, NOW) is True           # unreadable record: buys blocked
    svc = CommandService(d, d.settings)
    assert "PIN" in ask(svc, "/resetloss")
    text = ask(svc, "1234")
    assert "기준" in text and "garbage" in text and "/resume" in text
    for key in ("kis_day_start", "kis_day_loss_alerted", "kis_day_loss_repause_noted"):
        assert read_kv(d, key) is None
    assert daily_loss_guard(d, sw.live, NOW) is False          # re-baselined at the next check
    assert read_kv(d, "kis_day_start")["equity"] == pytest.approx(512.30)


def test_resetloss_cannot_lift_a_real_loss():
    """A readable baseline of the current session over the cap is the env-only limit working: not resettable."""
    d, sw, fake, clock = live_setup()
    baseline = {"date": "2026-12-01", "equity": 600.0}         # equity now $512.30: loss $87.70 > $30
    kv(d, "kis_day_start", baseline)
    assert daily_loss_guard(d, sw.live, NOW) is True and d.runtime().mode.paused
    svc = CommandService(d, d.settings)
    ask(svc, "/resetloss")
    text = ask(svc, "1234")
    assert "텔레그램으로 풀 수 없습니다" in text and "다음 장" in text and "$30" in text and "$87.70" in text
    assert read_kv(d, "kis_day_start") == baseline
    ask(svc, "/resume")
    ask(svc, "1234")
    assert daily_loss_guard(d, sw.live, NOW) is True and d.runtime().mode.paused   # buys stay paused


def test_resetloss_clears_a_record_of_another_session():
    d, sw, fake, clock = live_setup()
    kv(d, "kis_day_start", {"date": "2026-11-27", "equity": 900.0})
    assert "지웠습니다" in reset_loss(d, NOW)
    assert read_kv(d, "kis_day_start") is None


def test_resetloss_needs_pin():
    d, sw, fake, clock = live_setup()
    kv(d, "kis_day_start", {"date": "x"})
    svc = CommandService(d, d.settings)
    ask(svc, "/resetloss")
    ask(svc, "9999")
    assert read_kv(d, "kis_day_start") == {"date": "x"}
    assert "없" in reset_loss(make_deps(), NOW)                # nothing stored: says so


# ------------------------------------------------------------------ stop-loss notices (live account)
def test_live_stop_loss_fill_is_announced_once():
    d, sw, fake, clock = live_setup(holdings=[("AAPL", 3, "60.0", "50.00")])
    oid = add_row(d, "open", side="sell", kind="stop_loss", qty=3, message=f"ODNO=0000777;ODT={ODT};AVG=60.0")
    fake.set("GET", CCNL_PATH, body=ccnl_body([ccnl_row("0000777", side="sell", ord_qty=3, filled=3,
                                                       price="50.00", ord_dt=ODT)]))
    DailyCycle(d).pre_open(SESSION, NOW)                       # the account sync records the fill
    assert row(d, oid).status == "filled"
    msgs = texts(d, "강제 손절 체결")
    assert len(msgs) == 1
    assert msgs[0].startswith("🛑 강제 손절 체결 (실전)")
    assert "AAPL 3주" in msgs[0] and "$50.00" in msgs[0] and "-$30.00" in msgs[0]
    notify_stop_loss_updates(d, NOW)
    assert len(texts(d, "강제 손절 체결")) == 1


def test_live_stop_loss_partial_and_rejection_are_announced_with_reason():
    d, sw, fake, clock = live_setup()
    register_secret("STOPLOSS-SECRET-123")
    part = add_row(d, "expired", side="sell", kind="stop_loss", qty=3, fill_qty=1, fill_price=49.0,
                   message=f"ODNO=0000777;ODT={ODT};AVG=60.0")
    rej = add_row(d, "rejected", side="sell", kind="stop_loss", ticker="MSFT", qty=2,
                  message="KIS 주문 거절 [X] token STOPLOSS-SECRET-123")
    notify_stop_loss_updates(d, NOW)
    p = texts(d, "일부 체결")
    r = texts(d, "강제 손절 거절")
    assert len(p) == 1 and "(실전)" in p[0] and "AAPL 1/3주" in p[0] and "사유" in p[0]
    assert len(r) == 1 and "MSFT 2주" in r[0] and "STOPLOSS-SECRET-123" not in r[0] and "***" in r[0]
    assert part and rej


# ------------------------------------------------------------------ Codex review: /stop re-checked per order
def _sell(key, kind="sell", ticker="AAPL", qty=1):
    return OrderIntent(ticker=ticker, side="sell", qty=qty, kind=kind, reason="t", idempotency_key=key)


def test_switching_broker_refuses_ordinary_orders_while_halted_in_paper_mode():
    from stockbot.telegram.commands import set_halted

    d, sw, fake, clock = live_setup(mode="paper")
    d.clock.now = NOW
    from pipe_fakes import hold

    hold(d, "UP3", qty=5)
    set_halted(d)
    res = sw.place(_sell("p1", ticker="UP3"), NOW)
    assert res.status == "cancelled" and res.guard == "HALTED"
    buy = OrderIntent(ticker="UP4", side="buy", qty=1, kind="new_buy", reason="t", idempotency_key="p2")
    assert sw.place(buy, NOW).guard == "HALTED"
    assert sw.place(_sell("p3", kind="stop_loss", ticker="UP3"), NOW).status == "filled"
    assert sw.place(_sell(f"liquidate:UP3:{NOW.isoformat()}", ticker="UP3"), NOW).status == "filled"
    assert sw.paper.positions()["UP3"].qty == 3


def test_stop_during_send_blocks_a_live_ordinary_sell_but_not_stop_loss():
    from stockbot.telegram.commands import set_halted

    d, sw, fake, clock = live_setup(holdings=[("AAPL", 2, "50.0", "50.00")])
    add_row(d, "filled", qty=2, fill_qty=2, fill_price=50.0, message="ODNO=0000555;ODT=20261201")
    assert sw.sync(NOW)

    def quote(call):                                           # /stop arrives while the order is being prepared
        set_halted(d)
        return 200, quote_body(last="50.00", base="50.00"), {}

    fake.set("GET", QUOTE_PATH, handler=quote)
    res = sw.place(_sell("s1"), NOW)
    assert res.status == "rejected" and res.guard == "HALTED"
    assert fake.calls_to(ORDER_PATH) == []
    res = sw.place(_sell("s2", kind="stop_loss"), NOW)
    assert res.status == "open" and len(fake.calls_to(ORDER_PATH)) == 1


def test_stop_during_the_sell_position_lookup_blocks_a_live_ordinary_sell():
    from stockbot.telegram.commands import set_halted

    d, sw, fake, clock = live_setup(holdings=[("AAPL", 2, "50.0", "50.00")])
    add_row(d, "filled", qty=2, fill_qty=2, fill_price=50.0, message="ODNO=0000555;ODT=20261201")
    assert sw.sync(NOW)

    def balance(call):                                         # /stop lands during the KIS balance lookup
        set_halted(d)
        return 200, balance_body([("AAPL", 2, "50.0", "50.00")]), {}

    fake.set("GET", BALANCE_PATH, handler=balance)
    sw.live.invalidate()
    res = sw.place(_sell("s1"), NOW)
    assert res.status == "rejected" and res.guard == "HALTED"
    assert fake.calls_to(ORDER_PATH) == []


# ------------------------------------------------------------------ secret-leak sweep
def test_no_secret_anywhere_after_full_flow(caplog, tmp_path, monkeypatch, capsys):
    import stockbot.__main__ as cli
    from kis_fake import order_error_body

    install_log_filter()
    caplog.set_level(logging.DEBUG)
    d, sw, fake, clock = live_setup(holdings=[])
    svc = CommandService(d, d.settings)
    replies: list[str] = []

    def say(text):
        replies.append(ask(svc, text, clock.now()))

    say("/kischeck")                                           # check
    assert sw.sync(clock.now())                                # sync
    ccnl_from_sent(fake, buy=False)                            # place: stays open, then expires
    buy = OrderIntent(ticker="AAPL", side="buy", qty=1, kind="new_buy", reason="t", idempotency_key="b1",
                      expires_at=clock.now() + timedelta(minutes=1))
    assert sw.place(buy, clock.now()).status == "open"
    clock.wait(120)
    sw.process_open_orders(clock.now())                        # cancel
    sw.process_open_orders(clock.now())
    assert rows(d)[0].status == "expired"
    fake.fail_next(QUOTE_PATH, "auth")                         # auth failure
    fake.fail_next(QUOTE_PATH, "auth")
    with pytest.raises(KisError):
        sw.get_quote("AAPL")
    assert d.runtime().mode.paused and texts(d, "실전 연결 오류")
    clock.wait(61)
    say("/resume")
    say("1234")
    fake.fail_next(ORDER_PATH, "timeout")                      # lost answer -> unknown
    lost = sw.place(OrderIntent(ticker="MSFT", side="buy", qty=1, kind="new_buy", reason="t",
                                idempotency_key="b2"), clock.now())
    assert lost.guard == "KIS_UNKNOWN"
    say("/status")
    say("/orders")
    unknown = [r for r in rows(d) if r.status == "unknown"]
    assert len(unknown) == 1
    say(f"/resolve {unknown[0].id} cancelled")
    say("1234")
    say("/resetloss")
    say("1234")
    say("/kischeck")
    # a forced stop-loss sell that KIS rejects with an error text echoing the key, secret and token
    add_row(d, "filled", ticker="NVDA", fill_qty=1, fill_price=50.0, message="ODNO=0000556;ODT=20261201")
    fake.set("GET", BALANCE_PATH, body=balance_body([("NVDA", 1, "50.0", "50.00")]))
    sw.live.invalidate()
    fake.queue("POST", ORDER_PATH, body=order_error_body(
        msg1=f"bad appkey {LIVE_KEY} appsecret {LIVE_SECRET} token {fake.issued_token}"))
    stop = sw.place(OrderIntent(ticker="NVDA", side="sell", qty=1, kind="stop_loss", reason="t",
                                idempotency_key="stop:NVDA"), clock.now())
    assert stop.status == "rejected"
    notify_stop_loss_updates(d, clock.now())
    assert any("***" in t for t in texts(d, "강제 손절 거절"))
    # a live round trip (its output) and the CLI check (stdout)
    trip = roundtrip(d, "AAPL", "live", clock.now, clock.wait, timeout_s=30)
    monkeypatch.setattr(cli, "_kis_deps", lambda: d)
    capsys.readouterr()
    cli.main(["--kis-check", "--kis-env", "live"])
    cli_out = capsys.readouterr().out
    # the web resolve response
    web_row = add_row(d, "unknown", ticker="AMZN", message="SENT=2026-12-01T15:30:00+00:00")
    c = TestClient(create_app(d, d.settings, static_dir=None, now_fn=clock.now))
    assert c.post("/api/login", json={"password": "pw"}).status_code == 200
    web = c.post(f"/api/orders/{web_row}/resolve", json={"action": "cancelled", "pin": "1234"})
    assert web.status_code == 200
    say("/stop")
    snap = gzip.decompress(make_snapshot(d.session_factory, tmp_path, clock.now()).read_bytes())  # backup
    raw = d.session_factory.kw["bind"].raw_connection()
    try:
        dump = "\n".join(raw.driver_connection.iterdump())
    finally:
        raw.close()
    assert fake.token_issues >= 1 and lost is not None
    secrets = [LIVE_KEY, LIVE_SECRET] + [f"fake-access-token-{k:04d}-abcdef" for k in range(1, fake.token_issues + 1)]
    raw_records = "\n".join(f"{r.msg} {r.args!r} {r.exc_text or ''} {r.stack_info or ''}" for r in caplog.records)
    places = {"db dump": dump, "log": caplog.text, "raw log records": raw_records,
              "notifier": "\n".join(m.text for m in d.notifier.messages), "replies": "\n".join(replies),
              "round trip": "\n".join(trip), "cli": cli_out, "web resolve": web.text}
    assert "토큰 OK" in places["replies"] and "/resolve" in places["replies"] and "긴급 정지" in places["replies"]
    assert trip and "통과" in cli_out and "정리" in web.json()["message"]
    for where, text in places.items():
        for s in secrets:
            assert s not in text, f"{s!r} leaked into {where}"
    for s in secrets:
        assert s.encode() not in snap, f"{s!r} leaked into the backup snapshot"
