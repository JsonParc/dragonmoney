"""Codex §7.12: independent pause reasons.

A pause used to be one flag + one text, and a second reason arriving while paused was dropped. /resetpeak then
read 'only the breaker' from that text and lifted a pause that a later auth error had also asked for. Now every
reason is kept under its own code, adding/removing one is an atomic compare-and-set on the runtime revision
(retried on conflict), /resetpeak removes only the breaker's reason, and buys resume only when none is left."""
import threading
from pathlib import Path

from test_switching import NOW, build

from stockbot.broker.ops import reset_peak
from stockbot.config import RuntimeConfig
from stockbot.db import init_db, make_engine, make_session_factory
from stockbot.pause import BREAKER, add_pause, clear_pauses, pause_reasons, remove_pause, update_runtime
from stockbot.settings_store import load_runtime, save_runtime
from stockbot.telegram.commands import resume_trading, set_halted, set_paused


def codes(d):
    return set(pause_reasons(d.runtime().mode))


def breaker_pause(d):
    """The real path: the post-close guards trip the breaker."""
    from stockbot.pipeline.daily import DailyCycle
    DailyCycle(d)._pause([(BREAKER, "서킷브레이커: 고점 대비 -25.0% (해제: /resetpeak, PIN)")])


def budget_with_loss(d, amount=120.0):
    from test_live_drawdown import loss, set_budget
    set_budget(d, 500)
    loss(d, amount)


# ------------------------------------------------------------------ the Codex repro, through real paths
def test_auth_pause_after_the_breaker_survives_resetpeak():
    d, sw, fake = build()
    budget_with_loss(d)
    breaker_pause(d)
    sw._record_error("KIS_AUTH", "credential rejected")       # arrives while already paused
    assert codes(d) == {BREAKER, "kis_conn"}
    text = reset_peak(d, NOW)
    m = d.runtime().mode
    assert m.paused and codes(d) == {"kis_conn"}
    assert "실전 연결 오류" in m.pause_reason and "/resume" in text


def test_codex_repro_generic_pause_text_is_not_the_breaker():
    d, sw, fake = build()
    set_paused(d, True, "서킷브레이커: 고점 대비 -25%")       # a user/legacy pause that only LOOKS like it
    sw._record_error("KIS_AUTH", "credential rejected")
    reset_peak(d, NOW)
    assert d.runtime().mode.paused


def test_reasons_added_one_after_another_are_all_kept():
    from stockbot.broker.live_gate import daily_loss_guard
    d, sw, fake = build()
    budget_with_loss(d)
    breaker_pause(d)
    sw._record_error("KIS_SCHEMA", "garbage")                  # API shape
    for _ in range(3):
        sw._record_error("KIS_API", "rejected")                # 3 consecutive real API errors
    sw._apply_foreign([("TSLA", 2, "TSLA 2주 보유 (봇 기록 0주)")])
    from stockbot.settings_store import set_kv
    with d.session_factory() as s:                              # today's baseline far above: over the daily cap
        set_kv(s, "kis_day_start", {"date": "2026-12-01", "equity": 10_000.0})
        s.commit()
    assert daily_loss_guard(d, sw.live, NOW) is True
    set_paused(d, True, "사용자 일시정지")
    assert codes(d) == {BREAKER, "kis_conn", "kis_errors", "kis_foreign", "daily_loss", "user"}
    reset_peak(d, NOW)
    assert codes(d) == {"kis_conn", "kis_errors", "kis_foreign", "daily_loss", "user"} and d.runtime().mode.paused


def test_resetpeak_alone_resumes_when_the_breaker_was_the_only_reason():
    d, sw, fake = build()
    budget_with_loss(d)
    breaker_pause(d)
    text = reset_peak(d, NOW)
    m = d.runtime().mode
    assert not m.paused and m.pause_reason is None and codes(d) == set() and "다시 허용" in text


def test_stop_survives_resetpeak():
    d, sw, fake = build()
    budget_with_loss(d)
    breaker_pause(d)
    set_halted(d)
    reset_peak(d, NOW)
    m = d.runtime().mode
    assert m.halted and m.paused and "halt" in codes(d)


def test_resume_clears_every_reason():
    d, sw, fake = build()
    breaker_pause(d)
    sw._record_error("KIS_AUTH", "x")
    set_halted(d)
    resume_trading(d)
    m = d.runtime().mode
    assert not m.paused and not m.halted and m.pause_reasons == {} and m.pause_reason is None


def test_legacy_pause_without_reasons_is_kept_by_resetpeak():
    """A pause stored before this change (flag + text only) cannot be proven to be the breaker's."""
    d, sw, fake = build()
    budget_with_loss(d)
    cfg = d.runtime()
    cfg.mode.paused, cfg.mode.pause_reason, cfg.mode.pause_reasons = True, "서킷브레이커: 고점 대비 -25%", {}
    d.save_runtime(cfg)
    reset_peak(d, NOW)
    assert d.runtime().mode.paused


def test_old_stored_runtime_without_the_field_loads():
    cfg = RuntimeConfig.model_validate({"mode": {"paused": True, "pause_reason": "old"}})
    assert pause_reasons(cfg.mode) == {"legacy": "old"}


def test_same_reason_twice_is_one_entry_and_one_alert():
    from stockbot.pipeline.daily import DailyCycle
    d, sw, fake = build()
    DailyCycle(d)._pause([(BREAKER, "서킷브레이커: A")])
    DailyCycle(d)._pause([(BREAKER, "서킷브레이커: B")])
    assert codes(d) == {BREAKER}
    assert len([m for m in d.notifier.messages if "자동 정지" in m.text]) == 1


def test_web_resume_clears_reasons_and_web_pause_records_one():
    from fastapi.testclient import TestClient
    from stockbot.web.app import create_app
    d, sw, fake = build()
    sw._record_error("KIS_AUTH", "x")
    c = TestClient(create_app(d, d.settings, static_dir=None, now_fn=lambda: NOW))
    assert c.post("/api/login", json={"password": "pw"}).status_code == 200
    r = c.patch("/api/settings", json={"mode": {"paused": False}, "pin": "1234"})
    assert r.status_code == 200 and codes(d) == set() and not d.runtime().mode.paused
    r = c.patch("/api/settings", json={"mode": {"paused": True}})
    assert r.status_code == 200 and codes(d) == {"user"}


# ------------------------------------------------------------------ races
class _Deps:
    def __init__(self, sf):
        self.session_factory = sf

    def runtime(self):
        with self.session_factory() as s:
            return load_runtime(s)

    def save_runtime(self, cfg):
        with self.session_factory() as s:
            save_runtime(s, cfg)
            s.commit()


def _file_deps(tmp_path):
    engine = make_engine(f"sqlite:///{Path(tmp_path) / 'race.db'}")
    init_db(engine)
    sf = make_session_factory(engine)
    d = _Deps(sf)
    d.save_runtime(RuntimeConfig())
    return d


def test_a_reason_added_between_read_and_write_is_not_lost(tmp_path):
    """remove_pause reads, another writer adds a reason, remove_pause's save conflicts and retries."""
    d = _file_deps(tmp_path)
    add_pause(d, BREAKER, "서킷브레이커")
    real_runtime, first = d.runtime, {"done": False}

    def racing_runtime():
        cfg = real_runtime()
        if not first["done"]:                                  # the other writer lands right after our read
            first["done"] = True
            add_pause(_Deps(d.session_factory), "kis_conn", "실전 연결 오류")
        return cfg

    d.runtime = racing_runtime
    remaining = remove_pause(d, BREAKER)
    d.runtime = real_runtime
    assert remaining == {"kis_conn": "실전 연결 오류"}
    m = d.runtime().mode
    assert m.paused and set(m.pause_reasons) == {"kis_conn"}


def test_concurrent_writers_keep_every_reason(tmp_path):
    d = _file_deps(tmp_path)
    errors = []
    start = threading.Barrier(8)

    def worker(k):
        try:
            start.wait(5)
            add_pause(_Deps(d.session_factory), f"code{k}", f"사유 {k}")
        except Exception as e:  # pragma: no cover
            errors.append(e)

    ts = [threading.Thread(target=worker, args=(k,)) for k in range(8)]
    [t.start() for t in ts]
    [t.join(20) for t in ts]
    assert not errors
    assert set(d.runtime().mode.pause_reasons) == {f"code{k}" for k in range(8)}


def test_concurrent_add_and_resetpeak_never_lose_the_new_reason(tmp_path):
    d = _file_deps(tmp_path)
    for _ in range(20):
        update_runtime(d, clear_pauses)
        add_pause(d, BREAKER, "서킷브레이커")
        start = threading.Barrier(2)
        t1 = threading.Thread(target=lambda: (start.wait(5), remove_pause(_Deps(d.session_factory), BREAKER)))
        t2 = threading.Thread(target=lambda: (start.wait(5), add_pause(_Deps(d.session_factory), "kis_conn", "x")))
        t1.start(), t2.start(), t1.join(10), t2.join(10)
        m = d.runtime().mode
        assert m.paused and set(m.pause_reasons) == {"kis_conn"}


# ------------------------------------------------------------------ Codex §7.14: the web pause path
def _web(d):
    from fastapi.testclient import TestClient
    from stockbot.web.app import create_app
    c = TestClient(create_app(d, d.settings, static_dir=None, now_fn=lambda: NOW))
    assert c.post("/api/login", json={"password": "pw"}).status_code == 200
    return c


def test_web_pause_while_already_paused_by_the_breaker_survives_resetpeak():
    d, sw, fake = build()
    budget_with_loss(d)
    breaker_pause(d)
    c = _web(d)
    assert c.patch("/api/settings", json={"mode": {"paused": True}}).status_code == 200
    assert codes(d) == {BREAKER, "user"}
    reset_peak(d, NOW)
    m = d.runtime().mode
    assert m.paused and codes(d) == {"user"} and m.pause_reason == "웹에서 일시정지"


def test_web_pause_keeps_its_own_text_not_the_merged_one():
    d, sw, fake = build()
    breaker_pause(d)
    c = _web(d)
    c.patch("/api/settings", json={"mode": {"paused": True, "pause_reason": "점검"}})
    assert d.runtime().mode.pause_reasons["user"] == "점검"


def test_plain_web_settings_save_while_paused_adds_no_user_reason():
    d, sw, fake = build()
    budget_with_loss(d)
    breaker_pause(d)
    c = _web(d)
    assert c.patch("/api/settings", json={"mode": {"automation": "semi"}}).status_code == 200
    assert c.patch("/api/settings", json={"report_time_kst": d.runtime().report_time_kst}).status_code == 200
    assert codes(d) == {BREAKER}
    reset_peak(d, NOW)
    assert not d.runtime().mode.paused and codes(d) == set()


def test_web_save_cannot_overwrite_reasons_raw():
    d, sw, fake = build()
    breaker_pause(d)
    c = _web(d)
    c.patch("/api/settings", json={"mode": {"pause_reasons": {}}, "pin": "1234"})
    assert codes(d) == {BREAKER}
