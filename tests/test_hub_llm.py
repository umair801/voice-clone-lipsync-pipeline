import pytest
import requests

from hub import llm
from hub.llm import AnthropicClient, LLMError, LLMNotConfigured


class Resp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def test_not_configured():
    with pytest.raises(LLMNotConfigured):
        AnthropicClient(api_key="").complete("s", "u")


def test_success_joins_text_blocks_and_sends_headers(monkeypatch):
    seen = {}

    def fake_post(url, headers, json, timeout):
        seen.update(url=url, headers=headers, json=json)
        return Resp(payload={"content": [{"type": "text", "text": "hel"}, {"type": "text", "text": "lo"}]})

    monkeypatch.setattr(llm.requests, "post", fake_post)
    out = AnthropicClient(api_key="k", model="m").complete("sys", "usr", max_tokens=50)
    assert out == "hello"
    assert seen["headers"]["x-api-key"] == "k"
    assert seen["headers"]["anthropic-version"] == "2023-06-01"
    assert seen["json"]["model"] == "m"
    assert seen["json"]["system"] == "sys"
    assert seen["json"]["messages"] == [{"role": "user", "content": "usr"}]


def test_http_error(monkeypatch):
    monkeypatch.setattr(llm.requests, "post", lambda *a, **k: Resp(status=429, text="slow down"))
    with pytest.raises(LLMError, match="429"):
        AnthropicClient(api_key="k").complete("s", "u")


def test_malformed_response(monkeypatch):
    monkeypatch.setattr(llm.requests, "post", lambda *a, **k: Resp(payload={"nope": 1}))
    with pytest.raises(LLMError, match="Unexpected"):
        AnthropicClient(api_key="k").complete("s", "u")


def test_network_failure_retries_then_raises(monkeypatch):
    calls = {"n": 0}

    def boom(*a, **k):
        calls["n"] += 1
        raise requests.exceptions.ConnectionError("down")

    monkeypatch.setattr(llm.requests, "post", boom)
    monkeypatch.setattr(llm._post.retry, "wait", lambda *a, **k: 0)
    with pytest.raises(LLMError, match="unreachable"):
        AnthropicClient(api_key="k").complete("s", "u")
    assert calls["n"] == 3
