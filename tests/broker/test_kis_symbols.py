from stockbot.broker.kis_symbols import kis_symbol, order_exchange, quote_exchange
from stockbot.data.universe import load_universe


def test_known_tickers():
    assert order_exchange("AAPL") == "NASD"
    assert order_exchange("JPM") == "NYSE"
    assert quote_exchange("NASD") == "NAS"
    assert quote_exchange("NYSE") == "NYS"
    assert quote_exchange("AMEX") == "AMS"


def test_unknown_ticker_is_none():
    assert order_exchange("ZZZZ") is None


def test_plain_ticker_symbol_unchanged():
    assert kis_symbol("AAPL") == "AAPL"


def test_share_class_ticker_refused_without_mapping():
    assert kis_symbol("BRK.B") is None


def test_share_class_ticker_uses_listed_kis_spelling():
    assert kis_symbol("BRK-B") == "BRK/B"


def test_csv_covers_universe():
    tickers = [e.ticker for e in load_universe()]
    covered = [t for t in tickers if order_exchange(t) is not None]
    assert len(covered) / len(tickers) >= 0.95
