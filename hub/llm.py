"""
Minimal Claude client over the Anthropic Messages REST API.

Built on `requests` (already a project dependency) rather than the vendor
SDK, same reasoning as core/payments.py: explicit retry and error handling,
no extra dependency to install on Windows. Agents depend on the small
`LLMClient` protocol, so tests inject a fake and never touch the network.
"""
from __future__ import annotations

from typing import Protocol

import requests
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from core.config import settings
from core.logging import get_logger

logger = get_logger(__name__)

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"


class LLMError(Exception):
    """The model call failed (network, HTTP error, unexpected response)."""


class LLMNotConfigured(LLMError):
    """No API key is configured."""


WEB_SEARCH_TOOL_TYPE = "web_search_20250305"
MAX_PAUSE_CONTINUATIONS = 2
MAX_FINDINGS = 10
RESEARCH_SYSTEM = (
    "You are a market researcher. Use web search to find current, checkable facts. "
    "Write short factual findings, each one sentence that a search result directly supports. "
    "No opinions, no predictions, no invented figures."
)


def parse_search_content(blocks: list[dict]) -> dict:
    """
    Turn a web-search response into findings. A finding is a claim the model wrote
    together with the page that supports it and the short excerpt the API returned
    for that citation. Text without a citation is dropped, so nothing in the result
    is unsupported by a page.
    """
    findings: list[dict] = []
    queries: list[str] = []
    problems: list[str] = []
    seen: set[tuple[str, str]] = set()
    for blk in blocks:
        kind = blk.get("type")
        if kind == "server_tool_use" and blk.get("name") == "web_search":
            q = (blk.get("input") or {}).get("query")
            if isinstance(q, str) and q:
                queries.append(q)
        elif kind == "web_search_tool_result":
            content = blk.get("content")
            if isinstance(content, dict) and content.get("type") == "web_search_tool_result_error":
                problems.append(f"Search error: {content.get('error_code', 'unknown')}")
        elif kind == "text":
            claim = " ".join(str(blk.get("text", "")).split())
            for cite in blk.get("citations") or []:
                url = cite.get("url") if isinstance(cite, dict) else None
                if cite.get("type") != "web_search_result_location" or not isinstance(url, str) or not url.startswith(("http://", "https://")):
                    continue
                if len(claim) < 15 or (claim, url) in seen:
                    continue
                seen.add((claim, url))
                findings.append({
                    "claim": claim, "url": url,
                    "title": str(cite.get("title") or "")[:200], "excerpt": str(cite.get("cited_text") or "")[:300],
                })
    return {"findings": findings[:MAX_FINDINGS], "queries": queries, "problems": problems}


class LLMClient(Protocol):
    def complete(self, system: str, user: str, max_tokens: int = 2000) -> str: ...


@retry(
    retry=retry_if_exception_type((requests.exceptions.ConnectionError, requests.exceptions.Timeout)),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=8),
    reraise=True,
)
def _post(payload: dict, api_key: str) -> requests.Response:
    return requests.post(
        ANTHROPIC_URL,
        headers={
            "x-api-key": api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        },
        json=payload,
        timeout=120,
    )


class AnthropicClient:
    def __init__(self, api_key: str | None = None, model: str | None = None) -> None:
        self._api_key = api_key if api_key is not None else settings.anthropic_api_key
        self._model = model or settings.anthropic_model
        # Running totals from the API's own `usage` field. Use one client per
        # run if you want per-run numbers (see MeteredLLM).
        self.usage: dict[str, int] = {"calls": 0, "input_tokens": 0, "output_tokens": 0, "calls_with_usage": 0}
        self.web_searches = 0  # billed searches reported by the API, kept apart from `usage`

    def _request(self, payload: dict) -> dict:
        if not self._api_key:
            raise LLMNotConfigured("ANTHROPIC_API_KEY is not set")
        try:
            resp = _post(payload, self._api_key)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
            raise LLMError(f"Model API unreachable: {exc}") from exc
        if resp.status_code != 200:
            raise LLMError(f"Model API returned HTTP {resp.status_code}: {resp.text[:300]}")
        try:
            body = resp.json()
            body["content"]  # must exist
        except (ValueError, KeyError, TypeError) as exc:
            raise LLMError(f"Unexpected model response: {resp.text[:300]}") from exc
        return body

    def complete(self, system: str, user: str, max_tokens: int = 2000) -> str:
        payload = {
            "model": self._model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user}],
        }
        body = self._request(payload)
        try:
            text = "".join(b["text"] for b in body["content"] if b.get("type") == "text")
        except (KeyError, TypeError) as exc:
            raise LLMError(f"Unexpected model response: {str(body)[:300]}") from exc
        self._record_usage(body)
        return text

    def research(self, prompt: str, max_searches: int = 5, max_tokens: int = 3000) -> dict:
        """
        Web research with the Claude web search tool. Returns
        {"findings": [...], "queries": [...], "problems": [...], "searches": n}.
        Needs web search enabled for the Anthropic organization; if it is not, the
        API answers HTTP 400 and this raises LLMError with that reason.
        """
        messages: list[dict] = [{"role": "user", "content": prompt}]
        blocks: list[dict] = []
        searches = 0
        for _ in range(MAX_PAUSE_CONTINUATIONS + 1):
            payload = {
                "model": self._model, "max_tokens": max_tokens, "system": RESEARCH_SYSTEM, "messages": messages,
                "tools": [{"type": WEB_SEARCH_TOOL_TYPE, "name": "web_search", "max_uses": max_searches}],
            }
            body = self._request(payload)
            blocks += body["content"]
            self._record_usage(body)
            searches += self._count_searches(body)  # per-call total for the return value
            if body.get("stop_reason") != "pause_turn":
                break
            messages = messages + [{"role": "assistant", "content": body["content"]}]
        out = parse_search_content(blocks)
        out["searches"] = searches
        return out

    @staticmethod
    def _count_searches(body: dict) -> int:
        usage = body.get("usage") if isinstance(body, dict) else None
        stu = usage.get("server_tool_use") if isinstance(usage, dict) else None
        n = stu.get("web_search_requests") if isinstance(stu, dict) else 0
        return n if isinstance(n, int) else 0

    def _record_usage(self, body: dict) -> None:
        self.usage["calls"] += 1
        self.web_searches += self._count_searches(body)
        usage = body.get("usage") if isinstance(body, dict) else None
        if isinstance(usage, dict) and isinstance(usage.get("input_tokens"), int) and isinstance(usage.get("output_tokens"), int):
            self.usage["input_tokens"] += usage["input_tokens"]
            self.usage["output_tokens"] += usage["output_tokens"]
            self.usage["calls_with_usage"] += 1


class MeteredLLM:
    """
    Wraps any LLMClient and counts calls. Token counts are reported only when
    the wrapped client exposes API-reported usage (AnthropicClient does); for
    any other client they stay None, never an estimate.
    """

    def __init__(self, inner: LLMClient) -> None:
        self._inner = inner
        self.calls = 0
        self._before = dict(getattr(inner, "usage", None) or {}) if hasattr(inner, "usage") else None
        self._searches_before = getattr(inner, "web_searches", None)

    def complete(self, system: str, user: str, max_tokens: int = 2000) -> str:
        out = self._inner.complete(system, user, max_tokens=max_tokens)
        self.calls += 1
        return out

    def research(self, prompt: str, max_searches: int = 5, max_tokens: int = 3000) -> dict:
        fn = getattr(self._inner, "research", None)
        if fn is None:
            raise LLMError("This model client cannot run web research.")
        out = fn(prompt, max_searches=max_searches, max_tokens=max_tokens)
        self.calls += 1
        return out

    def usage_snapshot(self) -> dict:
        snap = self._usage_core()
        now_searches = getattr(self._inner, "web_searches", None)
        if isinstance(now_searches, int) and isinstance(self._searches_before, int) and now_searches > self._searches_before:
            snap["web_searches"] = now_searches - self._searches_before
        return snap

    def _usage_core(self) -> dict:
        now = getattr(self._inner, "usage", None)
        if now is None or self._before is None:
            return {"llm_calls": self.calls, "llm_input_tokens": None, "llm_output_tokens": None}
        calls = now["calls"] - self._before["calls"]
        with_usage = now["calls_with_usage"] - self._before["calls_with_usage"]
        if calls != with_usage:  # some responses lacked usage: totals would be incomplete
            return {"llm_calls": self.calls, "llm_input_tokens": None, "llm_output_tokens": None}
        return {
            "llm_calls": self.calls,
            "llm_input_tokens": now["input_tokens"] - self._before["input_tokens"],
            "llm_output_tokens": now["output_tokens"] - self._before["output_tokens"],
        }
