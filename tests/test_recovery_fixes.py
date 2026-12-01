"""Final-review regressions: failures at persistence/network boundaries, without external services."""
import json
import logging
from datetime import timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

from pipe_fakes import make_deps, NOW, SESSION, MARKET_OPEN_NOW, hold
from stockbot.config import Settings, RuntimeConfig
from stockbot.db import make_engine, init_db, make_session_factory
from stockbot.halt_latch import active
from stockbot.models import RuntimeSetting, OrderRow, DebateRow, ScoreEvent
from stockbot.pipeline.daily import DailyCycle
from stockbot.scheduler import recover_post_close
from stockbot.settings_store import load_runtime, save_runtime, set_kv, RuntimeConflict
from stockbot.telegram.bot import TelegramPoller, KVOffsetStore
from stockbot.telegram.commands import CommandService, set_halted, resume_trading


def telegram(updates, requests):
    def handle(req):
        payload = json.loads(req.content)
        requests.append((req.url.path.rsplit('/', 1)[-1], payload))
        if req.url.path.endswith('/getUpdates'):
            # Model the SERVER filtering too, not just the client's post-fetch deduplication.
            return httpx.Response(200, json={'ok': True, 'result': [u for u in updates
                if u['update_id'] >= payload.get('offset', 0)]})
        return httpx.Response(200, json={'ok': True})
    return httpx.Client(transport=httpx.MockTransport(handle))


def message(uid, text):
    return {'update_id': uid, 'message': {'message_id': uid, 'date': 1800000000,
                                        'chat': {'id': 111}, 'text': text}}


def test_stale_settings_cannot_erase_stop():
    d = make_deps()
    stale = d.runtime()
    set_halted(d)
    stale.budget_usd = 9000
    with pytest.raises(RuntimeConflict):
        d.save_runtime(stale)
    assert d.runtime().mode.halted
    resume_trading(d)
    assert not d.runtime().mode.halted


def test_db_revision_protects_across_independent_engines(tmp_path):
    url = 'sqlite:///' + str(tmp_path / 'runtime.db')
    a, b = make_engine(url), make_engine(url)
    init_db(a)
    sa, sb = make_session_factory(a), make_session_factory(b)
    with sa() as s:
        save_runtime(s, RuntimeConfig()); s.commit()
    with sb() as s:
        stale = load_runtime(s)
    with sa() as s:
        cfg = load_runtime(s); cfg.mode.halted = True
        save_runtime(s, cfg); s.commit()
    with sb() as s, pytest.raises(RuntimeConflict):
        stale.budget_usd = 1
        save_runtime(s, stale)


def test_stop_survives_db_write_failure_and_new_engine(tmp_path, monkeypatch):
    d = make_deps()
    url = 'sqlite:///' + str(tmp_path / 'halt.db')
    eng = make_engine(url); init_db(eng)
    d.session_factory = make_session_factory(eng)
    original = d.save_runtime
    monkeypatch.setattr(d, 'save_runtime', lambda cfg: (_ for _ in ()).throw(OSError('DB down')))
    with pytest.raises(OSError):
        set_halted(d)
    assert active(eng)
    fresh = make_engine(url)
    with make_session_factory(fresh)() as s:
        assert load_runtime(s).mode.halted
    monkeypatch.setattr(d, 'save_runtime', original)
    resume_trading(d)
    with make_session_factory(fresh)() as s:
        assert not load_runtime(s).mode.halted


def test_telegram_claim_failure_latches_stop_without_ack(monkeypatch):
    d = make_deps(); svc = CommandService(d, d.settings)
    store = KVOffsetStore(d.session_factory)
    requests = []
    p = TelegramPoller('fake', svc, telegram([message(10, '/stop')], requests),
                       offset_store=store, now_fn=lambda: NOW)
    original = store.claim
    monkeypatch.setattr(store, 'claim', lambda *a: (_ for _ in ()).throw(OSError('DB down')))
    p.poll_once()
    assert d.runtime().mode.halted and p.offset == 0 and store.load() == 0
    assert any(name == 'sendMessage' and '⚠️' in body['text'] for name, body in requests)
    monkeypatch.setattr(store, 'claim', original)
    # New poller emulates restart: no in-memory seen IDs, stop is safely reprocessed.
    p2 = TelegramPoller('fake', svc, telegram([message(10, '/stop')], requests),
                        offset_store=store, now_fn=lambda: NOW)
    p2.poll_once()
    assert store.load() == 11 and d.runtime().mode.halted


@pytest.mark.parametrize('restart', [False, True])
def test_liquidate_is_not_repeated_after_receipt_finish_failure(monkeypatch, restart):
    d = make_deps(); hold(d, 'UP3', qty=3); d.clock.now = MARKET_OPEN_NOW
    svc = CommandService(d, d.settings)
    svc.handle_text(111, '/liquidate', MARKET_OPEN_NOW)
    svc.handle_text(111, '1234', MARKET_OPEN_NOW)
    update = {'update_id': 12, 'callback_query': {'id': 'cb', 'from': {'id': 111}, 'data': 'liquidate:yes'}}
    requests = []; store = KVOffsetStore(d.session_factory)
    original = store.finish
    monkeypatch.setattr(store, 'finish', lambda *a: (_ for _ in ()).throw(OSError('write failed')))
    p = TelegramPoller('fake', svc, telegram([update], requests), offset_store=store,
                       now_fn=lambda: MARKET_OPEN_NOW)
    p.poll_once()
    with d.session_factory() as s:
        sells = s.execute(select(OrderRow).where(OrderRow.side == 'sell')).scalars().all()
        assert len(sells) == 1 and sells[0].status == 'filled'
    assert store.load() == 0
    monkeypatch.setattr(store, 'finish', original)
    if restart:
        p = TelegramPoller('fake', CommandService(d, d.settings), telegram([update], requests),
                           offset_store=store, now_fn=lambda: MARKET_OPEN_NOW)
    p.poll_once()
    with d.session_factory() as s:
        assert len(s.execute(select(OrderRow).where(OrderRow.side == 'sell')).scalars().all()) == 1
    assert store.load() == 13


def test_quiet_week_fetch_omits_offset_and_receipts_survive_restart():
    d = make_deps(); requests = []; store = KVOffsetStore(d.session_factory)
    with d.session_factory() as s:
        set_kv(s, 'telegram_offset', 100000)
        set_kv(s, 'telegram_last_received', (NOW - timedelta(days=8)).isoformat())
        s.commit()
    upd = message(10, '/stop')
    p = TelegramPoller('fake', CommandService(d, d.settings), telegram([upd], requests),
                       offset_store=store, now_fn=lambda: NOW)
    p.poll_once()
    assert 'offset' not in requests[0][1]
    assert d.runtime().mode.halted and store.load() == 11
    resume_trading(d)
    # Even an offset-free recovery fetch must not reapply an old stop after an explicit resume.
    p2 = TelegramPoller('fake', CommandService(d, d.settings), telegram([upd], requests),
                        offset_store=store, now_fn=lambda: NOW + timedelta(days=8))
    p2.poll_once()
    assert not d.runtime().mode.halted


@pytest.mark.parametrize('bad', ['1,000', '$100', 'nan', '-1', True])
def test_invalid_limit_keeps_control_settings_but_closes_live_gate(bad):
    cfg = Settings(_env_file=None, web_password='pw', pin='1234', secret_key='k',
                   live_max_order_usd=bad)
    assert cfg.live_max_order_usd is None
    assert cfg.live_config_errors == ['STOCKBOT_LIVE_MAX_ORDER_USD']
    assert cfg.web_password == 'pw'


def test_invalid_live_switch_does_not_crash_or_enable_live():
    cfg = Settings(_env_file=None, web_password='pw', pin='1234', secret_key='k', live_trading_enabled='ture')
    assert cfg.live_trading_enabled is False and cfg.live_config_errors


def test_account_and_token_are_redacted_in_http_logs_and_notifications(caplog):
    from stockbot.broker.kis_client import KisClient
    from stockbot.secrets_filter import install_log_filter, register_secret
    from stockbot.telegram.bot import TelegramNotifier
    install_log_filter()
    KisClient('mock', 'long-fake-api-key', 'long-fake-api-secret', '87654321-01')
    register_secret('123456789:SECRET-TOKEN')
    with caplog.at_level(logging.INFO):
        logging.getLogger('httpx').info('GET https://example.test?CANO=87654321&account=8765432101')
    assert '87654321' not in caplog.text
    reqs = []
    n = TelegramNotifier('fake', [111], telegram([], reqs))
    n.send('failure: 87654321-01 token=123456789:SECRET-TOKEN')
    assert '87654321' not in reqs[0][1]['text'] and 'SECRET-TOKEN' not in reqs[0][1]['text']


def test_post_close_recovers_without_duplicate_debates_or_orders(monkeypatch):
    d = make_deps(); cycle = DailyCycle(d)
    original = cycle._guards
    monkeypatch.setattr(cycle, '_guards', lambda *a: (_ for _ in ()).throw(OSError('sync failure')))
    with pytest.raises(OSError):
        cycle.post_close(SESSION, NOW)
    with d.session_factory() as s:
        before = len(s.execute(select(DebateRow)).scalars().all())
        score_count = len(s.execute(select(ScoreEvent)).scalars().all())
    assert before > 0 and not cycle.done('post_close', SESSION)
    monkeypatch.setattr(cycle, '_guards', original)
    recover_post_close(cycle, NOW + timedelta(minutes=6))
    assert cycle.done('post_close', SESSION)
    with d.session_factory() as s:
        assert len(s.execute(select(DebateRow)).scalars().all()) == before
        assert len(s.execute(select(ScoreEvent)).scalars().all()) == score_count
        ids = [r.idempotency_key for r in s.execute(select(OrderRow)).scalars()]
        assert len(ids) == len(set(ids)) and ids


def test_post_close_retry_limit_survives_cycle_recreation(monkeypatch):
    d = make_deps(); calls = []
    def fail(*a):
        calls.append(1)
        raise OSError('down')
    monkeypatch.setattr(DailyCycle, '_post_close', fail)
    for k in range(4):
        with pytest.raises(OSError):
            DailyCycle(d).post_close(SESSION, NOW + timedelta(minutes=6*k))
    DailyCycle(d).post_close(SESSION, NOW + timedelta(minutes=30))
    assert len(calls) == 4
    assert any('한도 도달' in m.text for m in d.notifier.messages)


def test_import_drops_old_debate_receipts_and_does_not_reapply_scores():
    from stockbot.state_file import export_state, import_state
    from stockbot.debate.engine import DebateResult
    from stockbot.settings_store import get_kv
    source, target = make_deps(), make_deps()
    DailyCycle(source).post_close(SESSION, NOW)
    with target.session_factory() as s:
        set_kv(s, 'debate_recorded:1', {'decision_id': 99999}); s.commit()
    import_state(target, export_state(source, NOW))
    with target.session_factory() as s:
        assert get_kv(s, 'debate_recorded:1') is None
        debate = s.get(DebateRow, 1)
        before = len(s.execute(select(ScoreEvent)).scalars().all())
    decision = target.scoreboard.record_debate(1, DebateResult.model_validate(debate.result_json), 100)
    assert decision != 99999
    with target.session_factory() as s:
        assert len(s.execute(select(ScoreEvent)).scalars().all()) == before


def test_existing_database_runtime_revision_is_backfilled(tmp_path):
    engine = make_engine('sqlite:///' + str(tmp_path / 'legacy.db'))
    with engine.begin() as c:
        c.exec_driver_sql('CREATE TABLE runtime_settings (key VARCHAR PRIMARY KEY, value JSON NOT NULL)')
        c.exec_driver_sql('INSERT INTO runtime_settings (key, value) VALUES (?, ?)',
                         ('runtime', RuntimeConfig().model_dump_json()))
    init_db(engine)
    with make_session_factory(engine)() as s:
        cfg = load_runtime(s)
        assert cfg._revision == 0
        cfg.mode.halted = True
        save_runtime(s, cfg); s.commit()
        assert load_runtime(s).mode.halted
