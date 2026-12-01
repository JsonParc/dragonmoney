"""Emergency stop independent of a successful DB write. A file survives DB outages/restarts.

The marker contains no credentials. If both DB and filesystem are unavailable, memory still stops this
process and the Telegram update must remain unacknowledged. It is never cleared except by explicit resume.
"""
from __future__ import annotations

import threading
from pathlib import Path
from weakref import WeakKeyDictionary

_lock = threading.RLock()
_states = WeakKeyDictionary()


def _engine(bind):
    return getattr(bind, "engine", bind)


def _marker(bind):
    db = _engine(bind).url.database
    return Path(db + ".halt") if db and db != ":memory:" else None


def active(bind) -> bool:
    with _lock:
        if _states.get(_engine(bind), 0):
            return True
        try:
            path = _marker(bind)
            return path is not None and path.exists()
        except OSError:
            return True


def engage(session_factory) -> None:
    with session_factory() as s:
        bind = _engine(s.get_bind())
    with _lock:
        _states[bind] = _states.get(bind, 0) + 1
        path = _marker(bind)
        if path is not None:
            # Memory is already latched if the write fails. Caller must not acknowledge the command.
            with path.open("w", encoding="utf-8") as f:
                f.write("Emergency stop: explicit authenticated resume required.\n")
                f.flush()
                import os
                os.fsync(f.fileno())


def resume(session_factory, action):
    """Serialize explicit resume against a new in-process stop; DB CAS handles other settings writers."""
    with session_factory() as s:
        bind = _engine(s.get_bind())
    with _lock:
        action()
        path = _marker(bind)
        if path is not None:
            path.unlink(missing_ok=True)
        _states.pop(bind, None)
