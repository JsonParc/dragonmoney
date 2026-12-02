import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from pipe_fakes import NOW, SESSION, make_deps

from stockbot.pipeline.daily import DailyCycle
from stockbot.state_file import FORMAT, export_state, import_state
from stockbot.web.app import create_app

T = NOW + timedelta(hours=2)


@pytest.fixture
def trained():
    d = make_deps()
    DailyCycle(d).post_close(SESSION, NOW)
    cfg = d.runtime(); cfg.risk.stop_loss_pct = -0.11; cfg.rules_paper.allow_etf = True; d.save_runtime(cfg)
    # A distinct debate changes weights; replaying an existing debate is now idempotent.
    from stockbot.models import DebateRow
    result = _deadlock(d)
    with d.session_factory() as s:
        row = DebateRow(ticker=result.ticker, as_of=SESSION, kind="regular", deadlock=True,
                        result_json=result.model_dump(mode="json"), created_at=NOW)
        s.add(row)
        s.commit()
        debate_id = row.id
    d.scoreboard.record_debate(debate_id, result, 100)
    # a debate nobody answered no longer moves a weight (C45), so the weight change is put in directly
    with d.session_factory() as s:
        d.scoreboard._apply(s, debate_id, [("chart_trend", -1.0, "invalid")])
        s.commit()
    return d


def _deadlock(d):
    from stockbot.debate.engine import DebateResult
    from stockbot.debate.schema import Direction, PersuasionRecord
    return DebateResult(ticker="X", as_of=SESSION, kind="regular", rounds=[[]], direction=None,
                        shares={x: 0.0 for x in Direction}, resolved=None, deadlock=True,
                        persuasion=PersuasionRecord(), invalid_seats=["chart_trend"], referee_summary="")


def test_export_has_state_and_views(trained):
    f = export_state(trained, T)
    assert f["format"] == FORMAT and f["version"] == 1 and f["exported_at"]
    assert {"runtime", "seat_scores", "debates", "opinions", "equity_snapshots", "paper_cash",
            "debate_grades"} <= set(f["state"])
    assert "debate_value" in f["views"]["dashboard"]
    v = f["views"]
    assert {"dashboard", "debates", "debate_details", "news", "scoreboard", "settings"} <= set(v)
    assert v["debates"] and str(v["debates"][0]["id"]) in v["debate_details"]
    json.dumps(f)  # must be plain JSON


def test_export_never_contains_secrets(trained):
    text = json.dumps(export_state(trained, T))
    assert "1234" not in text and '"pw"' not in text and "secret" not in text.lower().replace("secret_documents", "")


def test_cache_is_optional(trained):
    assert "llm_calls" not in export_state(trained, T)["state"]
    assert "llm_calls" in export_state(trained, T, include_cache=True)["state"]


def test_roundtrip_into_fresh_bot(trained):
    f = json.loads(json.dumps(export_state(trained, T)))
    fresh = make_deps()
    summary = import_state(fresh, f)
    assert summary["debates"] == len(f["state"]["debates"]) > 0
    assert fresh.runtime().risk.stop_loss_pct == -0.11 and fresh.runtime().rules_paper.allow_etf
    assert fresh.scoreboard.weights() == trained.scoreboard.weights() != {s: 1.0 for s in trained.scoreboard.seat_ids}
    assert summary["debate_grades"] == len(f["state"]["debate_grades"]) > 0
    assert fresh.broker.cash() == pytest.approx(trained.broker.cash())


def test_import_rejects_foreign_files():
    with pytest.raises(ValueError):
        import_state(make_deps(), {"format": "something-else", "version": 1})


def test_web_export_and_pin_guarded_import(trained):
    c = TestClient(create_app(trained, trained.settings, now_fn=lambda: T))
    c.post("/api/login", json={"password": "pw"})
    f = c.get("/api/state/export").json()
    assert f["format"] == FORMAT
    assert c.post("/api/state/import", json={"file": f}).status_code == 403
    r = c.post("/api/state/import", json={"file": f, "pin": "1234"})
    assert r.status_code == 200 and r.json()["imported"]["debates"] > 0


def test_cli_export_import_and_demo(tmp_path):
    import subprocess
    import sys
    env = {"STOCKBOT_DB_URL": f"sqlite:///{(tmp_path / 't.db').as_posix()}", "STOCKBOT_WEB_PASSWORD": "pw",
           "STOCKBOT_PIN": "1234", "STOCKBOT_SECRET_KEY": "k", "SYSTEMROOT": r"C:\Windows", "PYTHONIOENCODING": "utf-8"}
    run = lambda *a: subprocess.run([sys.executable, "-m", "stockbot", *a], capture_output=True, env=env, cwd=tmp_path, timeout=180)
    demo = tmp_path / "demo.json"
    r = run("--export-demo", str(demo))
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")
    data = json.loads(demo.read_text(encoding="utf-8"))
    assert data["format"] == FORMAT and data["views"]["debates"]
    r = run("--import", str(demo))
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")
    out = tmp_path / "mine.json"
    assert run("--export", str(out)).returncode == 0
    assert json.loads(out.read_text(encoding="utf-8"))["state"]["debates"]


def _order(key, broker, status="filled", oid=None):
    d = {"idempotency_key": key, "ticker": "AAPL", "side": "buy", "qty": 1, "kind": "new_buy", "limit_price": 150.0,
         "status": status, "created_at": "2026-12-01T15:00:00", "broker": broker}
    if oid is not None:
        d["id"] = oid
    return d


def _orders(d):
    from sqlalchemy import select

    from stockbot.models import OrderRow
    with d.session_factory() as s:
        return {r.idempotency_key: (r.id, r.broker, r.status) for r in s.execute(select(OrderRow)).scalars()}


def test_import_never_touches_kis_orders():
    from stockbot.state_file import _load_row
    from stockbot.models import OrderRow

    d = make_deps()
    with d.session_factory() as s:
        for row in (_order("live1", "kis_live", oid=1), _order("live2", "kis_live", "unknown", oid=2),
                    _order("mock1", "kis_mock", "open", oid=3), _order("old_paper", "paper", oid=4)):
            s.add(_load_row(OrderRow, row))
        s.commit()
    f = {"format": FORMAT, "version": 1, "state": {"orders": [
        _order("pc_paper", "paper", oid=1),            # id clashes with a kept KIS row
        _order("pc_live", "kis_live", oid=10),         # KIS rows in a file are skipped
        _order("live1", "paper", oid=11),              # same key as a kept KIS row: the KIS row wins
    ]}}
    assert import_state(d, f)["orders"] == 1
    rows = _orders(d)
    assert rows["live1"] == (1, "kis_live", "filled") and rows["live2"] == (2, "kis_live", "unknown")
    assert rows["mock1"] == (3, "kis_mock", "open")
    assert "old_paper" not in rows and "pc_live" not in rows
    assert rows["pc_paper"][1] == "paper" and rows["pc_paper"][0] not in (1, 2, 3)


def test_import_refused_while_live_trading_enabled(trained):
    f = json.loads(json.dumps(export_state(trained, T)))
    before = _orders(trained)
    trained.settings = trained.settings.model_copy(update={"live_trading_enabled": True})
    with pytest.raises(ValueError, match="실전 거래가 켜져 있는 동안에는 학습 파일을 불러올 수 없습니다."):
        import_state(trained, f)
    c = TestClient(create_app(trained, trained.settings, now_fn=lambda: T))
    c.post("/api/login", json={"password": "pw"})
    r = c.post("/api/state/import", json={"file": f, "pin": "1234"})
    assert r.status_code == 422 and "실전 거래가 켜져 있는 동안" in r.json()["detail"]
    assert _orders(trained) == before
