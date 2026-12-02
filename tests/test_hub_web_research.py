"""Web research for the brief agent. Fakes only: no network, no paid calls."""
import json

import hub.llm as llm
from hub.brief_agent import BriefRequest, run_brief_agent
from hub.llm import AnthropicClient, LLMError, MeteredLLM, parse_search_content


class FakeResp:
    def __init__(self, body, status=200):
        self._body, self.status_code, self.text = body, status, str(body)

    def json(self):
        return self._body


def cite(url="https://example.com/a", text="excerpt", kind="web_search_result_location", title="A page"):
    return {"type": kind, "url": url, "title": title, "cited_text": text, "encrypted_index": "x"}


def blocks_fixture():
    return [
        {"type": "text", "text": "I will search."},
        {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "market size 2026"}},
        {"type": "web_search_tool_result", "tool_use_id": "s1", "content": [{"type": "web_search_result", "url": "https://example.com/a", "title": "A"}]},
        {"type": "text", "text": "The market is worth 10 billion dollars in 2026.", "citations": [cite()]},
        {"type": "text", "text": "\n2. "},  # no citation: dropped
        {"type": "text", "text": "Short.", "citations": [cite("https://example.com/b")]},  # too short: dropped
        {"type": "text", "text": "Growth is expected to stay near five percent a year.", "citations": [cite("ftp://example.com/c"), cite("https://example.com/d", kind="char_location")]},
        {"type": "text", "text": "Growth is expected to stay near five percent a year.", "citations": [cite("https://example.com/e", "e text")]},
    ]


def test_parse_keeps_only_claims_a_page_supports():
    out = parse_search_content(blocks_fixture())
    assert out["queries"] == ["market size 2026"]
    urls = [f["url"] for f in out["findings"]]
    assert urls == ["https://example.com/a", "https://example.com/e"]  # no ftp, no wrong citation type, no uncited text
    assert out["findings"][0]["excerpt"] == "excerpt"
    assert out["problems"] == []


def test_parse_reports_search_errors():
    out = parse_search_content([{"type": "web_search_tool_result", "tool_use_id": "s", "content": {"type": "web_search_tool_result_error", "error_code": "max_uses_exceeded"}}])
    assert out["findings"] == [] and out["problems"] == ["Search error: max_uses_exceeded"]


def test_parse_caps_findings():
    many = [{"type": "text", "text": f"Finding number {i} is a long enough claim.", "citations": [cite(f"https://example.com/{i}")]} for i in range(30)]
    assert len(parse_search_content(many)["findings"]) == 10


def body(content, searches=1, stop="end_turn", i=100, o=20):
    return {"content": content, "stop_reason": stop, "usage": {"input_tokens": i, "output_tokens": o, "server_tool_use": {"web_search_requests": searches}}}


def test_research_sends_the_search_tool_and_counts_searches(monkeypatch):
    sent = []
    monkeypatch.setattr(llm, "_post", lambda payload, key: (sent.append(payload), FakeResp(body(blocks_fixture(), searches=2)))[1])
    c = AnthropicClient(api_key="k", model="m")
    out = c.research("find things", max_searches=3)
    tool = sent[0]["tools"][0]
    assert tool == {"type": "web_search_20250305", "name": "web_search", "max_uses": 3}
    assert out["searches"] == 2 and c.web_searches == 2
    assert c.usage == {"calls": 1, "input_tokens": 100, "output_tokens": 20, "calls_with_usage": 1}  # token totals unchanged in shape


def test_research_continues_after_pause_turn_and_sends_content_back(monkeypatch):
    sent, q = [], [FakeResp(body([{"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "q1"}}], 1, "pause_turn")),
                   FakeResp(body([{"type": "text", "text": "Final finding that is long enough.", "citations": [cite()]}], 1))]
    monkeypatch.setattr(llm, "_post", lambda payload, key: (sent.append(json.loads(json.dumps(payload))), q.pop(0))[1])
    c = AnthropicClient(api_key="k")
    out = c.research("x")
    assert len(sent) == 2
    assert sent[1]["messages"][1]["role"] == "assistant" and sent[1]["messages"][1]["content"][0]["type"] == "server_tool_use"
    assert out["queries"] == ["q1"] and len(out["findings"]) == 1 and out["searches"] == 2


def test_research_gives_up_after_bounded_continuations(monkeypatch):
    calls = []
    monkeypatch.setattr(llm, "_post", lambda payload, key: (calls.append(1), FakeResp(body([], 0, "pause_turn")))[1])
    AnthropicClient(api_key="k").research("x")
    assert len(calls) == 3  # first call plus two continuations, never an endless loop


def test_research_surfaces_a_disabled_feature_as_llm_error(monkeypatch):
    monkeypatch.setattr(llm, "_post", lambda payload, key: FakeResp({"error": {"message": "web search is not enabled"}}, 400))
    try:
        AnthropicClient(api_key="k").research("x")
    except LLMError as exc:
        assert "400" in str(exc) and "not enabled" in str(exc)
    else:
        raise AssertionError("expected LLMError")


def test_metered_snapshot_adds_searches_only_when_some_ran(monkeypatch):
    monkeypatch.setattr(llm, "_post", lambda payload, key: FakeResp(body(blocks_fixture(), searches=3)))
    c = AnthropicClient(api_key="k")
    m = MeteredLLM(c)
    assert "web_searches" not in m.usage_snapshot()
    m.research("x", max_searches=3)
    snap = m.usage_snapshot()
    assert snap["web_searches"] == 3 and snap["llm_calls"] == 1 and snap["llm_input_tokens"] == 100


# ------------------------------------------------------------- brief agent
def words(n):
    return " ".join(f"word{i}" for i in range(n))


class ResearchLLM:
    def __init__(self, findings=None, error=None, sources=("E1",)):
        self.findings, self.error, self.sources, self.prompts = findings, error, list(sources), []

    def complete(self, system, user, max_tokens=2000):
        self.prompts.append(user)
        return json.dumps({"title": "T", "objective": "o", "audience": "a", "key_message": "k", "tone": "t", "script": words(50), "cta": "c", "sources": self.sources})

    def research(self, prompt, max_searches=5, max_tokens=3000):
        if self.error:
            raise self.error
        return {"findings": self.findings or [], "queries": ["q1", "q2"], "problems": [], "searches": 2}


FINDINGS = [
    {"claim": "The market grew five percent last year.", "url": "https://example.com/a", "title": "A", "excerpt": "grew 5%"},
    {"claim": "Buyers prefer refill packs.", "url": "https://example.com/b", "title": "B", "excerpt": ""},
]


def test_web_research_adds_cited_evidence_after_notes():
    llm_ = ResearchLLM(FINDINGS, sources=("E1", "E3"))
    r = run_brief_agent(BriefRequest(goal="Promote onboarding tool", research_notes="Notes here.", target_seconds=20, web_research=True), llm_)
    assert r.status == "ready_for_review"
    assert [e["label"] for e in r.evidence] == ["E1", "E2", "E3"]
    assert r.evidence[1]["source"] == "https://example.com/a" and 'page excerpt: "grew 5%"' in r.evidence[1]["text"]
    assert r.research == {"queries": ["q1", "q2"], "searches": 2, "findings_kept": 2}
    assert "https://example.com/b" in llm_.prompts[0]


def test_web_research_alone_is_enough_evidence():
    r = run_brief_agent(BriefRequest(goal="Promote onboarding tool", target_seconds=20, web_research=True), ResearchLLM(FINDINGS, sources=("E1",)))
    assert r.status == "ready_for_review" and r.evidence[0]["label"] == "E1" and r.evidence[0]["source"].startswith("https://")


def test_failed_research_without_notes_means_no_brief():
    llm_ = ResearchLLM(error=LLMError("web search is not enabled"))
    r = run_brief_agent(BriefRequest(goal="Promote onboarding tool", target_seconds=20, web_research=True), llm_)
    assert r.status == "failed" and r.brief is None and llm_.prompts == []
    assert any("not enabled" in p for p in r.problems)


def test_failed_research_with_notes_still_drafts_and_reports_the_problem():
    r = run_brief_agent(BriefRequest(goal="Promote onboarding tool", research_notes="Notes.", target_seconds=20, web_research=True), ResearchLLM(error=LLMError("boom")))
    assert r.status == "ready_for_review" and any("Web research failed" in p for p in r.problems)


def test_client_without_research_is_reported_not_crashed():
    class Plain:
        def complete(self, *a, **k):
            return json.dumps({"title": "T", "script": words(50), "sources": ["E1"]})

    r = run_brief_agent(BriefRequest(goal="Promote onboarding tool", research_notes="Notes.", target_seconds=20, web_research=True), Plain())
    assert any("not available" in p for p in r.problems)


def test_research_off_by_default_never_calls_the_researcher():
    llm_ = ResearchLLM(FINDINGS)
    llm_.research = lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not be called"))
    r = run_brief_agent(BriefRequest(goal="Promote onboarding tool", research_notes="Notes.", target_seconds=20), llm_)
    assert r.status == "ready_for_review" and r.research == {}
