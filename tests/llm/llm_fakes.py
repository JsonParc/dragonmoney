from stockbot.llm.base import LLMResponse


class ScriptedClient:
    """Returns scripted texts (or raises scripted exceptions) in order; repeats the last item."""

    def __init__(self, responses, is_free=True, supports_image=True, provider="fake", model="fake-1", cost=0.0):
        self.responses = list(responses)
        self.is_free = is_free
        self.supports_image = supports_image
        self.provider = provider
        self.model = model
        self.cost = cost
        self.calls = []

    def complete(self, req):
        self.calls.append(req)
        r = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(r, Exception):
            raise r
        return LLMResponse(text=r, provider=self.provider, model=self.model, input_tokens=10, output_tokens=5,
                           cost_usd=self.cost)


class _AnySeat(list):
    def __contains__(self, seat):
        return True


class NullBudget:
    """A cost guard that allows every call, paid ones included (tests that are not about cost control)."""

    def __init__(self):
        from types import SimpleNamespace
        self._cfg = SimpleNamespace(paid_seats=_AnySeat())
        self.reservations = []

    def config(self):
        return self._cfg

    def free_status(self, client, now):
        return "FREE_VERIFIED" if client.is_free else "PAID"

    def settle_usage(self, res, *a, **k):
        return True

    def reserve(self, seat, client, req, now, attempt=0):
        self.reservations.append((seat, client.provider, attempt))
        return object()

    def settle(self, res, resp):
        return True

    def release(self, res):
        return True

    def uncertain(self, res):
        return True
