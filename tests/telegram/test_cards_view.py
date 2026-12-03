"""C47 '카드 기록 보기': Telegram /cards and a button under each debate, and the card meanings on the web."""
from datetime import timedelta

from engine_helpers import SEAT_IDS, body
from fastapi.testclient import TestClient
from pipe_fakes import NOW, SESSION, make_deps
from sqlalchemy import select

from stockbot.models import DebateRow
from stockbot.pipeline.daily import DailyCycle
from stockbot.telegram.commands import CommandService, cards_text

T = NOW + timedelta(hours=2)


def _deps():
    script = {s: [body("BUY", size_pct=0.1, cards=["UPTREND", "VOL_SPIKE", "NOT_A_CARD"], risks=["VALUATION_RICH"])]
              for s in SEAT_IDS}
    d = make_deps(script)
    DailyCycle(d).post_close(SESSION, NOW)
    with d.session_factory() as s:
        first = s.execute(select(DebateRow.id).order_by(DebateRow.id)).scalars().first()
    return d, first


def test_cards_text_lists_every_seat_with_meanings_and_the_most_used():
    d, did = _deps()
    text = cards_text(d, did)
    assert text.startswith("🃏 카드 기록")
    assert "UPTREND(상승 추세)" in text and "위험 VALUATION_RICH(밸류에이션 부담)" in text
    assert "NOT_A_CARD" not in text                                  # unknown cards were dropped on the way in
    assert f"가장 많이 쓴 근거: UPTREND(상승 추세) {len(SEAT_IDS)}회" in text
    assert all(seat in text for seat in SEAT_IDS)


def test_debate_detail_has_a_cards_button_and_the_button_answers():
    d, did = _deps()
    svc = CommandService(d, d.settings)
    r = svc.handle_callback(111, f"debate:{did}", T)
    assert ("🃏 카드 기록 보기", f"cards:{did}") in (r.buttons or [])
    assert svc.handle_callback(111, f"cards:{did}", T).text.startswith("🃏 카드 기록")


def test_cards_command_lists_debates_or_shows_one():
    d, did = _deps()
    svc = CommandService(d, d.settings)
    r = svc.handle_text(111, "/cards", T)
    assert "고르세요" in r.text and any(cb == f"cards:{did}" for _, cb in r.buttons)
    assert svc.handle_text(111, f"/cards {did}", T).text.startswith("🃏 카드 기록")
    assert "없습니다" in svc.handle_text(111, "/cards 99999", T).text


def test_web_debate_detail_carries_the_card_meanings():
    from stockbot.web.app import create_app
    d, did = _deps()
    c = TestClient(create_app(d, d.settings, static_dir=None, now_fn=lambda: T))
    assert c.post("/api/login", json={"password": "pw"}).status_code == 200
    names = c.get(f"/api/debates/{did}").json()["card_names"]
    assert names == {"UPTREND": "상승 추세", "VALUATION_RICH": "밸류에이션 부담", "VOL_SPIKE": "거래량 급증"}
