"""Keep secrets out of logs and error text: a registry of secret values plus a redacting log hook."""
from __future__ import annotations

import logging
import threading
from urllib.parse import quote

MIN_LEN = 8
_lock = threading.Lock()
_secrets: set[str] = set()
_installed = False

_SECRET_FIELDS = (
    "telegram_token", "gdrive_client_secret", "gdrive_refresh_token", "gemini_key", "groq_key",
    "openai_key", "anthropic_key", "finnhub_key", "web_password", "pin", "secret_key",
    "kis_mock_app_key", "kis_mock_app_secret", "kis_live_app_key", "kis_live_app_secret",
    "kis_mock_account", "kis_live_account",
)


def register_secret(value: str | None) -> None:
    """Remember a value (e.g. a runtime access token) so redact() masks it. Values < 8 chars are ignored."""
    if value and len(value) >= MIN_LEN:
        with _lock:
            _secrets.add(value)
            _secrets.add(quote(value, safe=""))


def secret_values(settings) -> list[str]:
    out: list[str] = []
    for name in _SECRET_FIELDS:
        v = getattr(settings, name, None)
        if isinstance(v, str) and len(v) >= MIN_LEN and v not in out:
            out.append(v)
            if name.endswith("_account"):
                digits = v.replace("-", "")
                if len(digits) == 10 and digits.isdigit():
                    out.extend((digits, digits[:8]))
    return out


def redact(text: str) -> str:
    with _lock:
        values = sorted(_secrets, key=len, reverse=True)  # longest first so overlaps mask fully
    for v in values:
        text = text.replace(v, "***")
    return text


class RedactFilter(logging.Filter):
    """Masks registered secrets in the final message, traceback and stack info of a record."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # bad format/args: fall back to masking what we can
            msg = str(record.msg)
            if record.args:
                msg = f"{msg} {record.args}"
        record.msg = redact(msg)
        record.args = None
        if record.exc_info and record.exc_info[0] is not None and not record.exc_text:
            try:
                record.exc_text = logging.Formatter().formatException(record.exc_info)
            except Exception:
                record.exc_text = None
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return True


def install_log_filter() -> None:
    """Redact every log record. A logger-level filter on the root logger would skip records from child
    loggers, so the filter is applied when each record is created (idempotent)."""
    global _installed
    with _lock:
        if _installed:
            return
        flt = RedactFilter()
        old = logging.getLogRecordFactory()

        def factory(*args, **kwargs):
            record = old(*args, **kwargs)
            flt.filter(record)
            return record

        logging.setLogRecordFactory(factory)
        _installed = True


def register_settings_secrets() -> None:
    """Load Settings and register its secrets; never raises (some commands run without full env)."""
    try:
        from stockbot.config import Settings

        for v in secret_values(Settings()):
            register_secret(v)
    except Exception:
        pass
