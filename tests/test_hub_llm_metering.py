"""Token usage comes only from the API's own usage field, never an estimate."""
import pytest

import hub.llm as llm
from hub.llm import AnthropicClient, LLMError, MeteredLLM


class FakeResp:
    def __init__(self, body, status=200):
        self._body, self.status_code, self.text = body, status, str(body)

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def body(text="hi", usage=True, i=10, o=5):
    b = {"content": [{"type": "text", "text": text}]}
    if usage:
        b["usage"] = {"input_tokens": i, "output_tokens": o}
    return b


def patch(monkeypatch, *responses):
    q = list(responses)
    monkeypatch.setattr(llm, "_post", lambda payload, key: q.pop(0))


def test_usage_accumulates_from_api_numbers(monkeypatch):
    patch(monkeypatch, FakeResp(body(i=100, o=40)), FakeResp(body(i=50, o=10)))
    c = AnthropicClient(api_key="k")
    c.complete("s", "u"); c.complete("s", "u")
    assert c.usage == {"calls": 2, "input_tokens": 150, "output_tokens": 50, "calls_with_usage": 2}


def test_metered_reports_only_this_runs_delta(monkeypatch):
    patch(monkeypatch, FakeResp(body(i=7, o=3)), FakeResp(body(i=100, o=40)), FakeResp(body(i=1, o=2)))
    c = AnthropicClient(api_key="k")
    c.complete("s", "u")  # earlier run on the same client
    m = MeteredLLM(c)
    m.complete("s", "u"); m.complete("s", "u")
    assert m.usage_snapshot() == {"llm_calls": 2, "llm_input_tokens": 101, "llm_output_tokens": 42}


def test_missing_usage_field_yields_none_not_a_guess(monkeypatch):
    patch(monkeypatch, FakeResp(body(usage=False)), FakeResp(body(i=5, o=5)))
    m = MeteredLLM(AnthropicClient(api_key="k"))
    m.complete("s", "u"); m.complete("s", "u")
    snap = m.usage_snapshot()
    assert snap["llm_calls"] == 2 and snap["llm_input_tokens"] is None and snap["llm_output_tokens"] is None


def test_client_without_usage_reports_calls_only():
    class Plain:
        def complete(self, system, user, max_tokens=2000):
            return "x"

    m = MeteredLLM(Plain())
    m.complete("s", "u")
    assert m.usage_snapshot() == {"llm_calls": 1, "llm_input_tokens": None, "llm_output_tokens": None}


def test_failed_call_is_not_counted_as_usage(monkeypatch):
    patch(monkeypatch, FakeResp({"error": "x"}, status=500))
    c = AnthropicClient(api_key="k")
    with pytest.raises(LLMError):
        c.complete("s", "u")
    assert c.usage["calls"] == 0


def test_no_key_raises_not_configured():
    with pytest.raises(llm.LLMNotConfigured):
        AnthropicClient(api_key="").complete("s", "u")
