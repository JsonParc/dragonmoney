from datetime import date

from sqlalchemy import text

from stockbot.db import init_db, make_engine, make_session_factory
from stockbot.models import DebateGradeRow


def _old_db(tmp_path):
    """A DB created by an older version: debate_grades without the later columns."""
    eng = make_engine(f"sqlite:///{(tmp_path / 'old.db').as_posix()}")
    with eng.begin() as c:
        c.exec_driver_sql(
            "CREATE TABLE debate_grades (id INTEGER PRIMARY KEY, debate_id INTEGER, ticker VARCHAR, as_of DATE,"
            " ref_price FLOAT, first_direction VARCHAR, final_direction VARCHAR, deadlock BOOLEAN,"
            " seat_directions JSON, graded BOOLEAN, ret FLOAT)")
        c.exec_driver_sql("INSERT INTO debate_grades (debate_id, ticker, as_of, ref_price, deadlock, seat_directions,"
                          " graded) VALUES (1, 'OLD', '2024-06-03', 100, 0, '{}', 1)")
    return eng


def test_init_db_adds_missing_columns_and_keeps_rows(tmp_path):
    eng = _old_db(tmp_path)
    init_db(eng)
    with eng.connect() as c:
        cols = {r[1] for r in c.execute(text("PRAGMA table_info(debate_grades)"))}
    assert {"equal_direction", "horizons", "net", "regime", "scoring_version", "held", "horizons_done"} <= cols
    sf = make_session_factory(eng)
    with sf() as s:
        old = s.query(DebateGradeRow).filter_by(ticker="OLD").one()
        assert old.held is False and old.horizons_done is False  # NOT NULL columns got a default
        s.add(DebateGradeRow(debate_id=2, ticker="NEW", as_of=date(2024, 6, 4), ref_price=1.0,
                             seat_directions={}, graded=False))
        s.commit()


def test_init_db_twice_is_harmless(tmp_path):
    eng = _old_db(tmp_path)
    init_db(eng)
    init_db(eng)
