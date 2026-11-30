"""Keep secrets out of logs and error text: a registry of secret values plus a redacting log hook."""
from __future__ import annotations

import logging
import threading

MIN_LEN = 8
_lock = threading.Lock()
_secrets: set[str] = set()
_installed = False

_SECRET_FIELDS = (
    "telegram_token", "gdrive_client_secret", "gdrive_refresh_token", "gemini_key", "groq_key",
    "openai_key", "anthropic_key", "finnhub_key", "web_password", "pin", "secret_key",
    "kis_mock_app_key", "kis_mock_app_secret", "kis_live_app_key", "kis_live_app_secret",
)


def register_secret(value: str | None) -> None:
    """Remember a value (e.g. a runtime access token) so redact() masks it. Values < 8 chars are ignored."""
    if value and len(value) >= MIN_LEN:
        with _lock:
            _secrets.add(value)


def secret_values(settings) -> list[str]:
    out: list[str] = []
    for name in _SECRET_FIELDS:
        v = getattr(settings, name, None)
        if isinstance(v, str) and len(v) >= MIN_LEN and v not in out:
            out.append(v)
    return out


def redact(text: str) -> str:
    with _lock:
        values = sorted(_secrets, key=len, reverse=True)  # longest first so overlaps mask fully
    for v in values:
        text = text.replace(v, "***")
    return text


def _redact_arg(a):
    return redact(a) if isinstance(a, str) else a


class RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_redact_arg(a) for a in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: _redact_arg(a) for k, a in record.args.items()}
        return True


def install_log_filter() -> None:
    """Redact every log record. A logger-level filter on the root logger would skip records from child
    loggers, so the filter is applied when each record is created (idempotent)."""
    global _installed
    with _lock:
        if _installed:
            return
        _installed = True
    flt = RedactFilter()
    old = logging.getLogRecordFactory()

    def factory(*args, **kwargs):
        record = old(*args, **kwargs)
        flt.filter(record)
        return record

    logging.setLogRecordFactory(factory)
