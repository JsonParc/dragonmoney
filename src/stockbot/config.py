"""Static settings (.env) and runtime settings (stored in DB, editable from web/telegram)."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, PrivateAttr, TypeAdapter, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # an empty value (KEY= in .env, or a blank Render variable) counts as not set: optional values fall back to
    # their default (live switch off, hard limits missing -> live gate closed) instead of failing to parse
    model_config = SettingsConfigDict(env_prefix="STOCKBOT_", env_file=".env", extra="ignore", env_ignore_empty=True)
    live_config_errors: list[str] = Field(default_factory=list, exclude=True)

    @model_validator(mode="before")
    @classmethod
    def quarantine_invalid_live_settings(cls, values):
        """Keep authenticated controls available; invalid limits never become permissive defaults."""
        import math
        values = dict(values)
        errors = []
        for key in ("live_max_order_usd", "live_max_daily_buy_usd", "live_max_daily_loss_usd"):
            value = values.get(key)
            if value is None:
                continue
            try:
                parsed = TypeAdapter(float).validate_python(value)
                if isinstance(value, bool) or not math.isfinite(parsed) or parsed <= 0:
                    raise ValueError()
            except (ValueError, TypeError):
                values[key] = None
                errors.append("STOCKBOT_" + key.upper())
        if "live_trading_enabled" in values:
            try:
                TypeAdapter(bool).validate_python(values["live_trading_enabled"])
            except (ValueError, TypeError):
                values["live_trading_enabled"] = False
                errors.append("STOCKBOT_LIVE_TRADING_ENABLED")
        values["live_config_errors"] = errors
        return values

    db_url: str = "sqlite:///data/stockbot.db"
    data_dir: Path = Path("data")
    web_password: str
    pin: str
    secret_key: str
    telegram_token: str | None = None
    telegram_chat_ids: list[int] = []
    finnhub_key: str | None = None
    gemini_key: str | None = None
    groq_key: str | None = None
    openai_key: str | None = None
    anthropic_key: str | None = None
    # optional model id overrides (see llm/pricing.py DEFAULT_MODELS)
    gemini_model: str | None = None
    gemini_lite_model: str | None = None
    groq_model: str | None = None
    groq_alt_model: str | None = None
    groq_vision_model: str | None = None
    openai_model: str | None = None
    anthropic_model: str | None = None
    # off-server backup to the owner's Google Drive (python -m stockbot --drive-auth gives the refresh token)
    gdrive_client_id: str | None = None
    gdrive_client_secret: str | None = None
    gdrive_refresh_token: str | None = None
    backup_keep: int = 8                      # snapshots kept in Drive
    backup_max_db_mb: int = 800               # above this, old news is archived to Drive and pruned
    prune_llm_cache_days: int | None = None   # server only: drop LLM response cache older than N days
    # Korea Investment & Securities (KIS) broker: mock (virtual) and live accounts
    kis_mock_app_key: str | None = None
    kis_mock_app_secret: str | None = None
    kis_mock_account: str | None = None
    kis_live_app_key: str | None = None
    kis_live_app_secret: str | None = None
    kis_live_account: str | None = None
    live_trading_enabled: bool = False        # master switch for real-money orders
    live_max_order_usd: float | None = None
    live_max_daily_buy_usd: float | None = None
    live_max_daily_loss_usd: float | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()


class RiskConfig(BaseModel):
    min_adv_usd: float = 50_000_000
    max_adv_fraction: float = 0.01
    max_position_pct: float = 0.20
    max_holdings: int = 8
    stop_loss_pct: float = -0.15
    circuit_breaker_dd: float = -0.20
    max_orders_per_day: int = 10
    max_daily_notional_pct: float = 0.30
    churn_round_trips: int = 3
    churn_window_days: int = 5
    max_consecutive_losses: int = 5
    quote_stale_minutes: int = 15
    quote_jump_pct: float = 0.25


class DebateConfig(BaseModel):
    seats_per_team: int = 5  # C52: + one political analyst per team
    max_rebuttal_rounds: int = 2
    min_valid_seats: int = 5  # quorum: fewer valid answers (or a team missing) => no decision
    candidates_per_day: int = 5
    grading_horizon_days: int = 5
    neutral_threshold: float = 0.005
    hold_band: float = 0.02
    individual_point: float = 1.0
    magnitude_ref: float = 0.03   # a 3% move over the grading horizon = 1 individual point
    magnitude_cap: float = 3.0    # one call never earns/loses more than this many points
    cost_one_way: float = 0.003   # commission 0.25% + slippage 0.05% per side (paper broker); for net scores
    bonus: float = 2.0
    persuasion_penalty: float = 2.0
    deadlock_penalty: float = 1.0
    invalid_penalty: float = 1.0
    weight_min: float = 0.5
    weight_max: float = 1.5
    weight_ema_alpha: float = 0.2
    weight_k: float = 0.5


class CostConfig(BaseModel):
    """LLM cost control (plan 2026-12-01 §9, C27/C38). Limits are in KRW at a fixed calculation fx; every change
    needs the PIN (web: not a 'safe change'; Telegram: /costlimit, /paidseat, /freeverify)."""
    monthly_cap_usd: float = 10.0       # legacy (before KRW limits): kept so old stored settings still load
    alert_ratio: float = 0.8
    krw_per_usd: float = 1500.0         # calculation fx, stored on every ledger row (never re-applied to old rows)
    per_call_cap_krw: float = 500.0
    daily_cap_krw: float = 5000.0       # KST day
    monthly_cap_krw: float = 160000.0   # KST month
    total_cap_krw: float = 1000000.0    # never resets; raised only with the PIN
    free_daily_calls: int = 1500        # zero-cost (verified free) calls per KST day
    # seats that may fall back to a paid provider (OpenAI, Anthropic) after every free one failed; default none
    paid_seats: list[str] = Field(default_factory=list)
    # provider family -> {"until": ISO time, "evidence": text}: free (cost 0) only while verified and not expired;
    # otherwise a free-tier provider is priced at list price
    free_verified: dict[str, dict] = Field(default_factory=dict)


class ModeState(BaseModel):
    broker: Literal["paper", "real"] = "paper"
    automation: Literal["semi", "auto"] = "semi"
    paused: bool = False            # /pause: new buys only
    pause_reason: str | None = None  # display text: the reasons below joined
    # each active pause reason under its own code (stockbot.pause); kept even when already paused
    pause_reasons: dict[str, str] = Field(default_factory=dict)
    # /stop emergency halt: no debates, no LLM calls, no buys, no ordinary sells. Forced stop-loss sells (and an
    # explicit /liquidate) still run. Cleared only by /resume (PIN).
    halted: bool = False
    halt_reason: str | None = None


def trading_halted(cfg) -> bool:
    """True while the /stop emergency halt is in force. Takes a RuntimeConfig or a ModeState. Anything but an
    explicit False counts as halted (fail closed). Every new LLM or order path must check this."""
    mode = getattr(cfg, "mode", cfg)
    return getattr(mode, "halted", False) is not False


class TradingRules(BaseModel):
    """What the bot may buy. Kept separately for paper and real trading."""

    allow_etf: bool = False            # plain ETFs (SPY, QQQ, sector/bond/gold ETFs)
    allow_leveraged_etf: bool = False  # leveraged / inverse products (SOXL, TQQQ, SQQQ ...)
    allow_low_volume: bool = False     # drop the min average dollar-volume floor (1%-of-volume order cap stays)


class SeatAssignment(BaseModel):
    seat_id: str
    providers: list[str]


class RuntimeConfig(BaseModel):
    _revision: int | None = PrivateAttr(default=None)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    debate: DebateConfig = Field(default_factory=DebateConfig)
    cost: CostConfig = Field(default_factory=CostConfig)
    mode: ModeState = Field(default_factory=ModeState)
    seats: list[SeatAssignment] = []
    budget_usd: float = 10_000
    rebuy_auto: bool = True
    news_poll_minutes: int = 10
    severity_threshold: int = 4
    emergency_daily_max: int = 3  # C54: emergency debates per US session, all holdings together, best priority first
    report_time_kst: str = "17:30"
    rules_paper: TradingRules = Field(default_factory=TradingRules)
    rules_real: TradingRules = Field(default_factory=TradingRules)

    def active_rules(self) -> TradingRules:
        return self.rules_real if self.mode.broker == "real" else self.rules_paper
