import json

import pytest

from hub.brief_agent import BriefRequest, parse_json_object, run_brief_agent, validate_draft
from hub.feedback import FeedbackStore
from hub.llm import LLMError
from hub.research import EvidenceItem


def words(n, prefix="word"):
    return " ".join(f"{prefix}{i}" for i in range(n))


def good_draft(**over):
    d = {
        "title": "Faster onboarding",
        "objective": "Drive demo signups",
        "audience": "ops managers",
        "key_message": "Onboarding takes days, not weeks",
        "tone": "direct",
        "script": words(50),  # 20s * 2.5 = 50 words
        "cta": "Book a demo",
        "sources": ["E1"],
    }
    d.update(over)
    return d


class FakeLLM:
    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts = []

    def complete(self, system, user, max_tokens=2000):
        self.prompts.append(user)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, str) else json.dumps(reply)


def req(**over):
    base = dict(goal="Promote onboarding tool", research_notes="Customers say onboarding takes weeks.", target_seconds=20)
    base.update(over)
    return BriefRequest(**base)


def test_happy_path_ready_for_review():
    llm = FakeLLM([good_draft()])
    result = run_brief_agent(req(), llm)
    assert result.status == "ready_for_review"
    assert result.requires_human_approval is True
    assert result.attempts == 1
    assert result.brief.sources == ["E1: notes"]
    assert result.issues == []


def test_no_evidence_fails_without_calling_model():
    llm = FakeLLM([])
    result = run_brief_agent(req(research_notes="", urls=[]), llm)
    assert result.status == "failed"
    assert "grounding" in result.error
    assert result.brief is None
    assert llm.prompts == []


def test_revises_after_invalid_json_then_succeeds():
    llm = FakeLLM(["sorry, here you go: not json", good_draft()])
    result = run_brief_agent(req(), llm)
    assert result.status == "ready_for_review"
    assert result.attempts == 2
    assert "not valid JSON" in llm.prompts[1]


def test_json_in_code_fence_is_accepted():
    llm = FakeLLM(["```json\n" + json.dumps(good_draft()) + "\n```"])
    assert run_brief_agent(req(), llm).status == "ready_for_review"


def test_script_too_short_triggers_revision_with_feedback_in_prompt():
    llm = FakeLLM([good_draft(script=words(10)), good_draft()])
    result = run_brief_agent(req(), llm)
    assert result.status == "ready_for_review"
    assert result.attempts == 2
    assert "words; target" in llm.prompts[1]


def test_script_too_long_never_fixed_ends_needs_review():
    llm = FakeLLM([good_draft(script=words(200))] * 3)
    result = run_brief_agent(req(), llm, max_attempts=3)
    assert result.status == "needs_review"
    assert result.attempts == 3
    assert any("words; target" in i for i in result.issues)
    assert result.brief is not None  # draft kept for the reviewer, never auto-approved
    assert result.requires_human_approval


def test_invented_source_is_rejected():
    llm = FakeLLM([good_draft(sources=["E9"]), good_draft(sources=["E9"]), good_draft(sources=["E9"])])
    result = run_brief_agent(req(), llm)
    assert result.status == "needs_review"
    assert any("unknown evidence labels" in i for i in result.issues)


def test_missing_sources_rejected():
    llm = FakeLLM([good_draft(sources=[])] * 3)
    result = run_brief_agent(req(), llm)
    assert result.status == "needs_review"
    assert any("at least one" in i for i in result.issues)


def test_banned_phrase_caught_then_fixed():
    bad = good_draft(script="guaranteed results " + words(48))
    llm = FakeLLM([bad, good_draft()])
    result = run_brief_agent(req(banned_phrases=["guaranteed results"]), llm)
    assert result.status == "ready_for_review"
    assert result.attempts == 2
    assert result.brief.banned_phrases == ["guaranteed results"]


def test_required_phrase_enforced():
    llm = FakeLLM([good_draft()] * 3)
    result = run_brief_agent(req(required_phrases=["book a demo today"]), llm)
    assert result.status == "needs_review"
    assert any("required phrase missing" in i for i in result.issues)


def test_required_phrase_present_passes_and_is_on_brief():
    script = "book a demo today " + words(47)
    llm = FakeLLM([good_draft(script=script)])
    result = run_brief_agent(req(required_phrases=["Book a demo today"]), llm)
    assert result.status == "ready_for_review"
    assert result.brief.required_phrases == ["Book a demo today"]


def test_model_failure_marks_failed():
    llm = FakeLLM([LLMError("boom")])
    result = run_brief_agent(req(), llm)
    assert result.status == "failed"
    assert "boom" in result.error
    assert result.brief is None


def test_feedback_lessons_reach_prompt_and_result(tmp_path):
    store = FeedbackStore(tmp_path / "fb.json")
    store.add("old", "rejected", "Open with the customer problem")
    llm = FakeLLM([good_draft()])
    result = run_brief_agent(req(), llm, feedback_store=store)
    assert "Open with the customer problem" in llm.prompts[0]
    assert result.lessons_used == ["Open with the customer problem"]


def test_url_evidence_is_cited_with_its_source(monkeypatch):
    from hub import research
    import socket

    monkeypatch.setattr(
        research.socket, "getaddrinfo",
        lambda host, port, proto=0, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )

    class R:
        status_code = 200
        headers = {"Content-Type": "text/html"}
        def iter_content(self, chunk_size=1):
            yield b"<p>Competitors charge per seat.</p>"

    llm = FakeLLM([good_draft(sources=["E1", "E2"])])
    result = run_brief_agent(req(urls=["https://example.com/p"]), llm, http_get=lambda u: R())
    assert result.status == "ready_for_review"
    assert result.brief.sources == ["E1: notes", "E2: https://example.com/p"]


def test_unreachable_url_with_notes_still_runs_and_reports_problem():
    llm = FakeLLM([good_draft()])
    result = run_brief_agent(req(urls=["http://localhost/x"]), llm)
    assert result.status == "ready_for_review"
    assert len(result.problems) == 1


def test_parse_json_object_errors():
    with pytest.raises(ValueError):
        parse_json_object("no braces here")
    with pytest.raises(ValueError):
        parse_json_object("{not valid}")


def test_validate_draft_schema_error_returns_no_brief():
    brief, issues = validate_draft({"title": "t", "sources": ["E1"]}, req(), [EvidenceItem("E1", "notes", "x")])
    assert brief is None
    assert any("schema error" in i for i in issues)


def test_request_bounds():
    with pytest.raises(Exception):
        BriefRequest(goal="x", target_seconds=5)
    with pytest.raises(Exception):
        BriefRequest(goal="ab")
