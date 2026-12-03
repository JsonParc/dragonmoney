"""Consistent, compressed copy of the SQLite DB — streamed through files so a 512 MB server never holds it in RAM."""
from __future__ import annotations

import gzip
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

from stockbot.market_calendar import KST

# Tables left out of snapshots: regenerable caches. Anything holding secrets must be listed here too.
EXCLUDE_TABLES = ("llm_calls",)


def engine_of(session_factory):
    return session_factory.kw["bind"]


def make_snapshot(session_factory, work_dir: Path, now: datetime, prefix: str = "snapshot") -> Path:
    engine = engine_of(session_factory)
    if engine.dialect.name != "sqlite":
        raise RuntimeError("SQLite DB만 백업할 수 있습니다.")
    work_dir.mkdir(parents=True, exist_ok=True)
    raw = work_dir / f"{prefix}-{now.astimezone(KST):%Y%m%d-%H%M%S}.db"
    dest = sqlite3.connect(raw)
    try:
        src = engine.raw_connection()
        try:
            src.driver_connection.backup(dest)  # online backup API: consistent even while the bot writes
        finally:
            src.close()
        have = {r[0] for r in dest.execute("select name from sqlite_master where type='table'")}
        for t in EXCLUDE_TABLES:
            if t in have:
                dest.execute(f"DELETE FROM {t}")
        dest.commit()
        dest.execute("VACUUM")
    finally:
        dest.close()
    gz = raw.with_name(raw.name + ".gz")
    with open(raw, "rb") as fin, gzip.open(gz, "wb", compresslevel=6) as fout:
        shutil.copyfileobj(fin, fout, 1 << 20)
    raw.unlink()
    return gz
