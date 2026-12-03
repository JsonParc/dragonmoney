from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from stockbot.config import RuntimeConfig, Settings
from stockbot.settings_store import load_runtime, save_runtime


@dataclass
class Deps:
    session_factory: Any
    settings: Settings
    prices: Any            # PriceStore
    news: Any              # NewsStore
    news_sources: list
    scorer: Any            # SentimentScorer
    verifier: Any          # NewsVerifier
    engine: Any            # DebateEngine
    scoreboard: Any        # Scoreboard
    broker: Any            # Broker (SwitchingBroker in the app: paper or live by runtime mode)
    executor: Any          # Executor
    approvals: Any         # ApprovalQueue
    notifier: Any          # Notifier
    health: Any            # Health
    budget: Any            # BudgetTracker
    universe: list[str] = field(default_factory=list)
    chart_dir: Path = Path("data/charts")
    render_charts: bool = True
    backup: Any = None     # BackupService
    router: Any = None     # LLMRouter (reports / Q&A)
    fundamentals: Any = None  # FundamentalsStore
    real_broker: Any = None   # KisBroker for the live account (only when all live KIS env values exist)
    live_gate: Any = None     # LiveGate (the live double lock)
    mock_broker: Any = None   # KisBroker for the 모의투자 account: READ ONLY display (C50), never ordered on
    card: Any = None          # C53 card bot (stockbot.cardbot.CardDeps): its own paper balance, card debates

    def runtime(self) -> RuntimeConfig:
        with self.session_factory() as s:
            return load_runtime(s)

    def save_runtime(self, cfg: RuntimeConfig) -> None:
        with self.session_factory() as s:
            save_runtime(s, cfg)
            s.commit()
