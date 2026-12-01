"""Independent buy-pause reasons (Codex §7.12).

`mode.paused` stays the one flag every buy check reads (fail closed). `mode.pause_reasons` keeps each reason under
its own code, so a reason that arrives while already paused is recorded, and lifting one reason (e.g. /resetpeak
for the drawdown breaker) can never lift another. `mode.pause_reason` is the joined text for display.

Every change is a read-modify-write on the runtime config, whose save is a compare-and-set on its revision
(settings_store.RuntimeConflict): on a conflict the change is re-applied to the fresh config, so concurrent writers
never drop each other's reasons.

A pause stored before this module existed (paused, no reasons) is read as one 'legacy' reason: only /resume
(which clears everything) lifts it.
"""
from __future__ import annotations

from typing import Callable, TypeVar

from stockbot.settings_store import RuntimeConflict

T = TypeVar("T")

BREAKER = "breaker"            # drawdown circuit breaker (lifted by /resetpeak)
USER = "user"                  # /pause, web pause
HALT = "halt"                  # /stop (with the halt flag)
DAILY_LOSS = "daily_loss"      # live daily loss cap
KIS_CONN = "kis_conn"          # live auth / API shape / sync failure
KIS_ERRORS = "kis_errors"      # live API errors 3x in a row
KIS_FOREIGN = "kis_foreign"    # holdings / orders the bot does not know
AUTO = "auto"                  # other post-close / open guards (churn, losses, quotes, daily limits)
LEGACY = "legacy"              # stored before reasons existed
ATTEMPTS = 8


def pause_reasons(mode) -> dict[str, str]:
    """{code: text} of the active pause; {} when not paused. A pause without recorded reasons is 'legacy'."""
    if getattr(mode, "paused", False) is False:
        return {}
    r = dict(getattr(mode, "pause_reasons", None) or {})
    if not r:
        r[LEGACY] = getattr(mode, "pause_reason", None) or "일시정지"
    return r


def _apply(mode, reasons: dict[str, str]) -> None:
    mode.pause_reasons = dict(reasons)
    mode.paused = bool(reasons)
    mode.pause_reason = "; ".join(reasons.values()) if reasons else None


def clear_pauses(cfg) -> None:
    """Every reason off (/resume)."""
    _apply(cfg.mode, {})


def update_runtime(deps, fn: Callable[..., T]) -> T:
    """fn(cfg) edits a FRESH runtime config and returns a result; saved as a compare-and-set, re-applied to the
    newer config on a conflict (at most ATTEMPTS times, then the conflict propagates)."""
    for k in range(ATTEMPTS):
        cfg = deps.runtime()
        out = fn(cfg)
        try:
            deps.save_runtime(cfg)
            return out
        except RuntimeConflict:
            if k == ATTEMPTS - 1:
                raise
    raise AssertionError("unreachable")


def add_pauses(deps, items: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Pause new buys for each (code, text), kept alongside any other reason, in one atomic change. Returns the
    items whose code was not active before; an active code keeps its first text."""
    def fn(cfg) -> list[tuple[str, str]]:
        r = pause_reasons(cfg.mode)
        new = []
        for code, text in items:
            if code not in r:
                r[code] = text
                new.append((code, text))
        _apply(cfg.mode, r)
        return new
    return update_runtime(deps, fn)


def add_pause(deps, code: str, text: str) -> bool:
    """add_pauses for one reason. True when the code was not active before."""
    return bool(add_pauses(deps, [(code, text)]))


def remove_pause(deps, code: str) -> dict[str, str]:
    """Lift only `code`; buys resume only when no other reason is left. Returns the reasons still active."""
    def fn(cfg) -> dict[str, str]:
        r = pause_reasons(cfg.mode)
        r.pop(code, None)
        _apply(cfg.mode, r)
        return r
    return update_runtime(deps, fn)
