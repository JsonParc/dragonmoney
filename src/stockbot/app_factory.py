"""Wire real implementations together."""
from __future__ import annotations

from datetime import datetime, timezone

from stockbot.config import RuntimeConfig, Settings
from stockbot.db import init_db, make_engine, make_session_factory
from stockbot.pipeline.deps import Deps


def build_deps(settings: Settings, runtime_cfg: RuntimeConfig | None = None, session_factory=None) -> Deps:
    from stockbot.secrets_filter import install_log_filter, register_secret, secret_values

    install_log_filter()
    for v in secret_values(settings):
        register_secret(v)
    from stockbot.broker.live_gate import LiveGate
    from stockbot.broker.paper import PaperBroker
    from stockbot.broker.switching import SwitchingBroker
    from stockbot.data.fundamentals import FinnhubFundamentals, FundamentalsStore, YFinanceFundamentals
    from stockbot.data.news import FinnhubSource, GoogleNewsSource, NewsStore, RssSource, SecEdgarSource, load_feeds
    from stockbot.data.prices import PriceStore, YFinanceFetcher
    from stockbot.data.quotes import finnhub_quote_fn, yfinance_quote_fn
    from stockbot.data.universe import load_universe
    from stockbot.data.verify import NewsVerifier
    from stockbot.debate.engine import DebateEngine
    from stockbot.debate.seats import DEFAULT_SEATS
    from stockbot.execution.approvals import ApprovalQueue
    from stockbot.execution.executor import Executor
    from stockbot.health import Health
    from stockbot.llm.budget import BudgetTracker
    from stockbot.llm.router import build_router
    from stockbot.notify import ConsoleNotifier
    from stockbot.scoring.scoreboard import Scoreboard
    from stockbot.sentiment.scorers import get_scorer
    from stockbot.settings_store import load_runtime
    from stockbot.telegram.bot import TelegramNotifier

    if session_factory is None:
        engine = make_engine(settings.db_url)
        init_db(engine)
        session_factory = make_session_factory(engine)
    if runtime_cfg is None:
        with session_factory() as s:
            runtime_cfg = load_runtime(s)

    sources = [RssSource(load_feeds()), GoogleNewsSource(), SecEdgarSource()]
    if settings.finnhub_key:
        sources.append(FinnhubSource(settings.finnhub_key))
    quote_fn = finnhub_quote_fn(settings.finnhub_key) if settings.finnhub_key else yfinance_quote_fn()
    paper = PaperBroker(session_factory, quote_fn, initial_cash=runtime_cfg.budget_usd)
    approvals = ApprovalQueue(session_factory)
    notifier = (TelegramNotifier(settings.telegram_token, settings.telegram_chat_ids)
                if settings.telegram_token and settings.telegram_chat_ids else ConsoleNotifier())

    def runtime_fn():
        with session_factory() as s:
            return load_runtime(s)

    # ONE cost guard for every LLM call, the cost display and the buy block (limits read fresh: PIN changes apply
    # at once); its restore-detection watermark lives next to the database, outside it
    budget = BudgetTracker(session_factory, runtime_cfg.cost, cfg_fn=lambda: runtime_fn().cost,
                           watermark_path=settings.data_dir / "cost_watermark.json", notifier=notifier)
    router = build_router(settings, runtime_cfg, session_factory, budget=budget)
    if settings.live_config_errors:
        notifier.send("⚠️ 실전 환경변수 형식 오류: " + ", ".join(settings.live_config_errors)
                      + " — 실전 주문은 차단됩니다(손절 포함). 제어 화면은 유지합니다. Render에서 수정하세요.")
    real_broker = build_live_broker(settings, session_factory, notifier)

    gate = LiveGate(settings, session_factory, runtime_fn, lambda: datetime.now(timezone.utc))
    broker = SwitchingBroker(paper, real_broker, gate, runtime_fn, settings, session_factory, notifier=notifier)
    seats = [s.seat_id for s in DEFAULT_SEATS]
    deps = Deps(
        session_factory=session_factory, settings=settings, prices=PriceStore(session_factory, YFinanceFetcher()),
        news=NewsStore(session_factory), news_sources=sources, scorer=get_scorer(),
        verifier=NewsVerifier(session_factory), engine=DebateEngine(DEFAULT_SEATS, router, runtime_cfg.debate),
        scoreboard=Scoreboard(session_factory, runtime_cfg.debate, seats), broker=broker,
        executor=Executor(session_factory, broker, approvals, notifier,
                          buy_block_fn=lambda: budget.buy_block_reason(datetime.now(timezone.utc))),
        approvals=approvals, notifier=notifier, health=Health(session_factory), budget=budget,
        universe=[e.ticker for e in load_universe()], chart_dir=settings.data_dir / "charts", router=router,
        fundamentals=FundamentalsStore(session_factory, ([FinnhubFundamentals(settings.finnhub_key)]
                                                         if settings.finnhub_key else []) + [YFinanceFundamentals()]),
    )
    deps.real_broker = real_broker
    deps.live_gate = gate
    deps.mock_broker = build_mock_broker(settings, session_factory, notifier)  # C50: shown, never ordered on
    deps.backup = build_backup(deps, settings)
    deps.card = _card_bot(deps)
    return deps


def _card_bot(deps: Deps):
    """C53: the card bot on data/card_bot.db; a failure only turns it off (the main bot never depends on it)."""
    import logging

    from stockbot.cardbot import build_card_bot
    from stockbot.secrets_filter import redact

    try:
        return build_card_bot(deps)
    except Exception as e:  # noqa: BLE001
        logging.getLogger(__name__).error(redact(f"card bot not started: {type(e).__name__}: {e}"))
        return None


def build_live_broker(settings: Settings, session_factory, notifier):
    """KisBroker on the LIVE server, only when all three live env values exist (else None)."""
    return _build_kis("live", settings.kis_live_app_key, settings.kis_live_app_secret, settings.kis_live_account,
                      session_factory, notifier)


def build_mock_broker(settings: Settings, session_factory, notifier):
    """KisBroker on the MOCK (virtual trading) server from STOCKBOT_KIS_MOCK_*, or None. Orders only from the
    --kis-check / --kis-roundtrip command line tools; the bot itself trades paper or live and only READS this
    account for display (C50: web home, /positions)."""
    return _build_kis("mock", settings.kis_mock_app_key, settings.kis_mock_app_secret, settings.kis_mock_account,
                      session_factory, notifier)


def _build_kis(env: str, key, secret, account, session_factory, notifier):
    import logging

    from stockbot.broker.kis import KisBroker
    from stockbot.broker.kis_client import KisClient
    from stockbot.secrets_filter import redact

    if not (key and secret and account):
        return None
    try:
        client = KisClient(env, key, secret, account)
    except ValueError as e:  # e.g. a malformed account number: no broker (real mode stays refused)
        logging.getLogger(__name__).error(redact(f"KIS {env} client not created: {e}"))
        return None
    return KisBroker(client, session_factory, notifier, f"kis_{env}")


def build_backup(deps, settings: Settings):
    from stockbot.backup.drive import DriveClient
    from stockbot.backup.service import BackupService

    drive = (DriveClient(settings.gdrive_client_id, settings.gdrive_client_secret, settings.gdrive_refresh_token)
             if settings.gdrive_client_id and settings.gdrive_client_secret and settings.gdrive_refresh_token else None)
    docs = deps.notifier if hasattr(deps.notifier, "send_document") else None
    return BackupService(deps, drive=drive, docs=docs, work_dir=settings.data_dir / "backup_tmp",
                         keep=settings.backup_keep, prune_llm_days=settings.prune_llm_cache_days,
                         max_db_bytes=settings.backup_max_db_mb * 1024 * 1024)
