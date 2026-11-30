from __future__ import annotations

from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


def make_engine(url: str) -> Engine:
    if url in ("sqlite://", "sqlite:///:memory:"):
        engine = create_engine(url, connect_args={"check_same_thread": False}, poolclass=StaticPool)
    else:
        if url.startswith("sqlite:///"):
            Path(url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(url, connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_conn, _):  # noqa: ANN001
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA journal_mode=WAL")
        cur.close()

    return engine


def make_session_factory(engine: Engine) -> sessionmaker:
    return sessionmaker(bind=engine, expire_on_commit=False)


def init_db(engine: Engine) -> None:
    from stockbot import models  # noqa: F401  (register tables)

    models.Base.metadata.create_all(engine)
    add_missing_columns(engine, models.Base.metadata)


def _sql_default(col) -> str | None:
    """A constant SQL default for an existing-row backfill, from the column's Python default."""
    d = col.default.arg if col.default is not None else None
    if callable(d):  # e.g. dict / list factories for JSON columns
        try:
            d = d(None)
        except TypeError:
            d = d()
    if isinstance(d, bool):
        return "1" if d else "0"
    if isinstance(d, (int, float)):
        return repr(d)
    if isinstance(d, str):
        return "'" + d.replace("'", "''") + "'"
    if isinstance(d, (dict, list)):
        import json

        return "'" + json.dumps(d) + "'"
    return None


def add_missing_columns(engine: Engine, metadata) -> list[str]:
    """create_all never alters existing tables: add columns introduced by newer code (SQLite only).

    Existing rows keep their data; new columns get the model's default (or NULL). Never drops or renames."""
    if engine.dialect.name != "sqlite":
        return []
    added: list[str] = []
    with engine.begin() as conn:
        for table in metadata.sorted_tables:
            have = {r[1] for r in conn.exec_driver_sql(f'PRAGMA table_info("{table.name}")')}
            if not have:
                continue
            for col in table.columns:
                if col.name in have:
                    continue
                ddl = f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {col.type.compile(engine.dialect)}'
                default = _sql_default(col)
                if default is not None:
                    ddl += f" DEFAULT {default}"
                if not col.nullable and default is not None:
                    ddl += " NOT NULL"
                conn.exec_driver_sql(ddl)
                added.append(f"{table.name}.{col.name}")
    return added
