import logging

from stockbot.config import Settings
from stockbot.secrets_filter import install_log_filter, redact, register_secret, secret_values


def test_redact_masks_registered_values():
    register_secret("APPKEY-123456")
    assert redact("err appkey=APPKEY-123456 x") == "err appkey=*** x"


def test_register_secret_ignores_short_values():
    register_secret("short")
    assert redact("a short b") == "a short b"


def test_log_filter_redacts_messages_and_args(caplog):
    install_log_filter()
    install_log_filter()  # idempotent
    register_secret("SECRETSECRET")
    with caplog.at_level(logging.WARNING):
        logging.getLogger("x").warning("boom %s", "SECRETSECRET")
        logging.getLogger("x").warning("direct SECRETSECRET")
    assert "SECRETSECRET" not in caplog.text
    assert "***" in caplog.text
    # installing twice must not stack wrappers: the factory is replaced only once
    f1 = logging.getLogRecordFactory()
    install_log_filter()
    assert logging.getLogRecordFactory() is f1


def test_secret_values_collects_kis_keys():
    s = Settings(_env_file=None, web_password="pw", pin="1234", secret_key="k",
                 kis_live_app_key="LIVEKEY1234", kis_mock_app_secret="MOCKSECRET99",
                 telegram_token="123456:TELEGRAMTOKEN", gdrive_refresh_token="1//refresh-token")
    vals = secret_values(s)
    for v in ("LIVEKEY1234", "MOCKSECRET99", "123456:TELEGRAMTOKEN", "1//refresh-token"):
        assert v in vals
    assert "pw" not in vals and "1234" not in vals and "k" not in vals


def test_live_trading_disabled_by_default():
    s = Settings(_env_file=None, web_password="pw", pin="1234", secret_key="k")
    assert s.live_trading_enabled is False
    assert s.live_max_order_usd is None and s.kis_live_account is None
