"""The /stop halt is checked before EVERY provider attempt (fallback chain, complete_json retry), and the SDK
clients never retry on their own (Task 8, Codex follow-up)."""
from datetime import datetime, timezone

import pytest
from llm_fakes import ScriptedClient
from pydantic import BaseModel

from stockbot.llm.base import LLMError, LLMHalted, LLMRequest
from stockbot.llm.router import LLMRouter, complete_json

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
REQ = LLMRequest(system="s", user="u")


class _Free:
    def allow(self, c, now):
        return True

    def record(self, r, now):
        pass


class Flag:
    def __init__(self):
        self.halted = False

    def __call__(self):
        return self.halted


class HaltsThenFails(ScriptedClient):
    """/stop lands while this provider's call is in flight, then the call fails (timeout, 5xx...)."""

    def __init__(self, flag):
        super().__init__([LLMError("timeout")], provider="first")
        self.flag = flag

    def complete(self, req):
        self.flag.halted = True
        return super().complete(req)


def test_halt_during_first_provider_never_reaches_the_fallback():
    flag = Flag()
    first, second = HaltsThenFails(flag), ScriptedClient(["answer"], provider="second")
    r = LLMRouter({"reporter": [first, second]}, _Free(), blocked_fn=flag)
    with pytest.raises(LLMHalted):
        r.complete("reporter", REQ, NOW)
    assert len(first.calls) == 1 and second.calls == []


def test_no_halt_still_falls_back():
    first, second = ScriptedClient([LLMError("x")]), ScriptedClient(["answer"])
    r = LLMRouter({"reporter": [first, second]}, _Free(), blocked_fn=lambda: False)
    assert r.complete("reporter", REQ, NOW).text == "answer"


class Out(BaseModel):
    a: int


def test_halt_between_complete_json_attempts_sends_no_second_request():
    flag = Flag()

    class NotJsonThenHalt(ScriptedClient):
        def complete(self, req):
            out = super().complete(req)
            flag.halted = True                                 # /stop arrives before the retry
            return out

    client = NotJsonThenHalt(["not json"])
    r = LLMRouter({"seat": [client]}, _Free(), blocked_fn=flag)
    with pytest.raises(LLMHalted):
        complete_json(r, "seat", REQ, Out, NOW)
    assert len(client.calls) == 1


def test_sdk_clients_never_retry_on_their_own():
    from stockbot.llm.providers import AnthropicClient, OpenAICompatClient

    assert OpenAICompatClient("groq", None, "k", "m", True, False)._client.max_retries == 0
    assert AnthropicClient("k", "m")._client.max_retries == 0
