"""C53: the card bot calls the router as 'card:<seat>'. It rides that seat's chain on FREE providers only (never
paid, whatever paid_seats says) and is recorded in the cost ledger under its own name. free_calls_today counts
today's verified-free calls (the card bot keeps a reserve for the main bot's emergency debates)."""
from datetime import datetime, timedelta, timezone

import pytest
from llm_fakes import ScriptedClient
from sqlalchemy import select

from stockbot.config import CostConfig
from stockbot.llm.base import AllProvidersFailed, LLMError, LLMRequest
from stockbot.llm.budget import BudgetTracker
from stockbot.llm.router import LLMRouter
from stockbot.models import LLMSpend

NOW = datetime(2026, 12, 1, 6, 30, tzinfo=timezone.utc)
FREE_OK = {"fake": {"until": "2027-03-01T00:00:00+00:00", "evidence": "test"}}


def req():
    return LLMRequest(system="sys", user="hello")


@pytest.fixture
def budget(session_factory):
    return BudgetTracker(session_factory, CostConfig(free_verified=FREE_OK, paid_seats=["news_case"]))


def test_card_seat_never_reaches_a_paid_provider(budget):
    free = ScriptedClient([LLMError("down")])
    paid = ScriptedClient(["p"], is_free=False, provider="openai", model="gpt-5-mini")
    router = LLMRouter({"news_case": [free, paid]}, budget)
    assert router.complete("news_case", req(), NOW).text == "p"          # the main seat may (paid_seats)
    paid.calls.clear()
    with pytest.raises(AllProvidersFailed):
        router.complete("card:news_case", req(), NOW)
    assert paid.calls == []


def test_card_seat_uses_the_base_chain_and_is_ledgered_under_its_own_name(budget, session_factory):
    free = ScriptedClient(["ok"])
    assert LLMRouter({"news_case": [free]}, budget).complete("card:news_case", req(), NOW).text == "ok"
    with session_factory() as s:
        assert s.execute(select(LLMSpend.seat_id)).scalars().all() == ["card:news_case"]


def test_free_calls_today_counts_only_today_kst_free_rows(budget):
    router = LLMRouter({"s": [ScriptedClient(["a", "b", "c"])]}, budget)
    router.complete("s", req(), NOW - timedelta(days=1))                 # yesterday (KST)
    router.complete("s", req(), NOW)
    router.complete("s", LLMRequest(system="sys", user="other"), NOW)
    assert budget.free_calls_today(NOW) == 2
