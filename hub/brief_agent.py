"""
Creative brief agent: market research in, structured creative brief out.

LangGraph flow:

    gather -> draft -> validate --(issues, attempts left)--> draft (revise)
                          |
                          +--(clean)--> finalize
                          +--(issues, no attempts left)--> finalize (needs_review)

Guarantees, enforced in code and not left to the prompt:
  * No evidence, no brief. If there are no notes and no readable URLs the
    agent stops with status "failed" instead of inventing market insight.
  * Every cited source must be one of the provided evidence labels.
  * The script length matches the target runtime (about 2.5 spoken words
    per second, within +/-25%).
  * Required phrases are present and banned phrases are absent in the script.
  * The result is never auto-approved. status is "ready_for_review" at best:
    a human decision is always the next step.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, TypedDict

from langgraph.graph import END, StateGraph
from pydantic import BaseModel, Field, ValidationError

from agents.tools.brief_alignment import normalize_words, phrase_present
from core.brief import CreativeBrief
from core.logging import get_logger
from hub.feedback import FeedbackStore
from hub.llm import LLMClient, LLMError
from hub.research import EvidenceItem, collect_evidence

logger = get_logger(__name__)

WORDS_PER_SECOND = 2.5
LENGTH_TOLERANCE = 0.25


class BriefRequest(BaseModel):
    goal: str = Field(min_length=3)
    product: str = ""
    audience: str = ""
    tone: str = ""
    target_seconds: int = Field(default=60, ge=10, le=600)
    research_notes: str = ""
    urls: list[str] = Field(default_factory=list)
    required_phrases: list[str] = Field(default_factory=list)
    banned_phrases: list[str] = Field(default_factory=list)
    web_research: bool = False  # let the agent search the web for market evidence
    max_web_searches: int = Field(default=5, ge=1, le=8)


class BriefAgentResult(BaseModel):
    status: str  # ready_for_review | needs_review | failed
    brief: CreativeBrief | None = None
    issues: list[str] = Field(default_factory=list)
    attempts: int = 0
    evidence: list[dict] = Field(default_factory=list)
    problems: list[str] = Field(default_factory=list)
    lessons_used: list[str] = Field(default_factory=list)
    requires_human_approval: bool = True
    error: str | None = None
    research: dict = Field(default_factory=dict)  # queries run and findings kept, when web research was used


class _State(TypedDict, total=False):
    request: BriefRequest
    evidence: list[EvidenceItem]
    problems: list[str]
    lessons: list[str]
    draft: dict | None
    brief: CreativeBrief | None
    issues: list[str]
    attempts: int
    status: str
    error: str | None
    research: dict


SYSTEM_PROMPT = (
    "You are a senior creative strategist writing a short-form video brief. "
    "You only use facts present in the EVIDENCE the user provides. Never invent "
    "statistics, quotes, customer names or claims. Reply with one JSON object and "
    "nothing else."
)


MAX_WEB_EVIDENCE_CHARS = 700


def _research_prompt(request: BriefRequest) -> str:
    return (
        "Research the market for this launch so a marketing team can brief a short video.\n"
        f"GOAL: {request.goal}\nPRODUCT: {request.product or 'not specified'}\n"
        f"AUDIENCE: {request.audience or 'not specified'}\n"
        "Look for current market size and growth, trends, how competitors position themselves, and what the "
        "audience cares about. Search, then write 4 to 8 short findings, one sentence each, each directly "
        "supported by a search result."
    )


def _web_evidence(findings: list[dict], start: int) -> list[EvidenceItem]:
    items: list[EvidenceItem] = []
    for i, f in enumerate(findings):
        text = f["claim"]
        if f.get("excerpt"):
            text += f' (page excerpt: "{f["excerpt"]}")'
        items.append(EvidenceItem(label=f"E{start + i}", source=f["url"], text=text[:MAX_WEB_EVIDENCE_CHARS]))
    return items


def _target_words(seconds: int) -> int:
    return int(round(seconds * WORDS_PER_SECOND))


def _build_prompt(request: BriefRequest, evidence: list[EvidenceItem], lessons: list[str], issues: list[str]) -> str:
    target = _target_words(request.target_seconds)
    lo = int(target * (1 - LENGTH_TOLERANCE))
    hi = int(target * (1 + LENGTH_TOLERANCE))
    ev = "\n\n".join(f"[{e.label}] ({e.source})\n{e.text}" for e in evidence)
    parts = [
        f"GOAL: {request.goal}",
        f"PRODUCT: {request.product or 'not specified'}",
        f"AUDIENCE: {request.audience or 'not specified'}",
        f"TONE: {request.tone or 'not specified'}",
        f"TARGET RUNTIME: {request.target_seconds} seconds, so the script must be {lo} to {hi} words.",
        f"EVIDENCE:\n{ev}",
    ]
    if request.required_phrases:
        parts.append("The script MUST contain these exact phrases: " + "; ".join(request.required_phrases))
    if request.banned_phrases:
        parts.append("The script MUST NOT contain: " + "; ".join(request.banned_phrases))
    if lessons:
        parts.append("LESSONS FROM PAST HUMAN REVIEWS (apply them):\n- " + "\n- ".join(lessons))
    if issues:
        parts.append("YOUR PREVIOUS DRAFT WAS REJECTED BY AUTOMATIC CHECKS. Fix every item:\n- " + "\n- ".join(issues))
    parts.append(
        "Return JSON with keys: title, objective, audience, key_message, tone, script, cta, "
        "sources. 'script' is the exact spoken text, plain sentences, no stage directions, and it never names or describes the tone or style (it is read aloud). Use a statistic only if it helps the key message. "
        "'sources' is a list of evidence labels you relied on, for example [\"E1\", \"E2\"]."
    )
    return "\n\n".join(parts)


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def parse_json_object(text: str) -> dict:
    cleaned = _FENCE.sub("", text.strip())
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object found in model output")
    obj = json.loads(cleaned[start : end + 1])
    if not isinstance(obj, dict):
        raise ValueError("model output is not a JSON object")
    return obj


def validate_draft(draft: dict, request: BriefRequest, evidence: list[EvidenceItem]) -> tuple[CreativeBrief | None, list[str]]:
    """Return (brief, issues). brief is None only when the draft cannot be parsed into the schema."""
    issues: list[str] = []
    labels = {e.label: e for e in evidence}

    raw_sources = draft.get("sources") or []
    if not isinstance(raw_sources, list):
        raw_sources = []
    cited = [str(s).strip() for s in raw_sources if str(s).strip()]
    unknown = [s for s in cited if s not in labels]
    if unknown:
        issues.append(f"sources cite unknown evidence labels: {', '.join(unknown)}. Allowed: {', '.join(labels)}")
    valid_cited = [s for s in cited if s in labels]
    if not valid_cited:
        issues.append("brief must cite at least one provided evidence label in 'sources'")

    required = list(dict.fromkeys([*request.required_phrases, *[str(p) for p in draft.get("required_phrases", []) if p]]))
    banned = list(dict.fromkeys([*request.banned_phrases, *[str(p) for p in draft.get("banned_phrases", []) if p]]))
    payload = {
        "title": draft.get("title", ""),
        "objective": draft.get("objective", "") or "",
        "audience": draft.get("audience", "") or request.audience,
        "key_message": draft.get("key_message", "") or "",
        "tone": draft.get("tone", "") or request.tone,
        "script": draft.get("script"),
        "cta": draft.get("cta", "") or "",
        "required_phrases": required,
        "banned_phrases": banned,
        "sources": [f"{lab}: {labels[lab].source}" for lab in valid_cited],
    }
    try:
        brief = CreativeBrief(**payload)
    except ValidationError as exc:
        return None, issues + [f"schema error: {e['loc']}: {e['msg']}" for e in exc.errors()]

    if not brief.title.strip():
        issues.append("title is empty")
    if not brief.key_message.strip():
        issues.append("key_message is empty")

    words = normalize_words(brief.script)
    target = _target_words(request.target_seconds)
    lo, hi = int(target * (1 - LENGTH_TOLERANCE)), int(target * (1 + LENGTH_TOLERANCE))
    if not words:
        issues.append("script is empty")
    elif not lo <= len(words) <= hi:
        issues.append(f"script has {len(words)} words; target for {request.target_seconds}s is {lo} to {hi}")
    for phrase in required:
        if not phrase_present(phrase, words):
            issues.append(f"required phrase missing from script: '{phrase}'")
    for phrase in banned:
        if normalize_words(phrase) and phrase_present(phrase, words):
            issues.append(f"banned phrase found in script: '{phrase}'")
    return brief, issues


def build_brief_graph(
    llm: LLMClient,
    feedback_store: FeedbackStore | None = None,
    http_get: Callable[..., Any] | None = None,
    max_attempts: int = 3,
):
    def gather(state: _State) -> dict:
        request = state["request"]
        kwargs = {"http_get": http_get} if http_get else {}
        evidence, problems = collect_evidence(request.research_notes, request.urls, **kwargs)
        research: dict = {}
        if request.web_research:
            researcher = getattr(llm, "research", None)
            found = None
            if researcher is None:
                problems.append("Web research is not available with this model client.")
            else:
                try:
                    found = researcher(_research_prompt(request), max_searches=request.max_web_searches)
                except LLMError as exc:
                    problems.append(f"Web research failed: {exc}")
            if found is not None:
                web = _web_evidence(found.get("findings", []), len(evidence) + 1)
                evidence += web
                problems += found.get("problems", [])
                research = {"queries": found.get("queries", []), "searches": found.get("searches"), "findings_kept": len(web)}
                if not web:
                    problems.append("Web research returned no findings that a page supports.")
        lessons = feedback_store.lessons() if feedback_store else []
        if not evidence:
            return {
                "evidence": [], "problems": problems, "lessons": lessons, "status": "failed", "research": research,
                "error": "No usable evidence: provide research notes, a readable public URL, or turn on web research. "
                         "The agent will not write a brief without grounding.",
            }
        return {"evidence": evidence, "problems": problems, "lessons": lessons, "attempts": 0, "issues": [], "research": research}

    def draft(state: _State) -> dict:
        attempts = state.get("attempts", 0) + 1
        prompt = _build_prompt(state["request"], state["evidence"], state.get("lessons", []), state.get("issues", []))
        try:
            raw = llm.complete(SYSTEM_PROMPT, prompt, max_tokens=2500)
        except LLMError as exc:
            return {"attempts": attempts, "status": "failed", "error": f"Model call failed: {exc}"}
        try:
            return {"attempts": attempts, "draft": parse_json_object(raw), "error": None}
        except (ValueError, json.JSONDecodeError) as exc:
            return {"attempts": attempts, "draft": None, "brief": None, "issues": [f"output was not valid JSON ({exc}); return one JSON object only"]}

    def validate(state: _State) -> dict:
        if state.get("status") == "failed":
            return {}
        if state.get("draft") is None:
            return {}  # parse issue already recorded by draft()
        brief, issues = validate_draft(state["draft"], state["request"], state["evidence"])
        return {"brief": brief, "issues": issues}

    def finalize(state: _State) -> dict:
        if state.get("status") == "failed":
            return {}
        if state.get("issues") or state.get("brief") is None:
            return {"status": "needs_review"}
        return {"status": "ready_for_review"}

    def after_gather(state: _State) -> str:
        return "finalize" if state.get("status") == "failed" else "draft"

    def after_draft(state: _State) -> str:
        return "finalize" if state.get("status") == "failed" else "validate"

    def after_validate(state: _State) -> str:
        if state.get("issues") and state.get("attempts", 0) < max_attempts:
            return "draft"
        return "finalize"

    g = StateGraph(_State)
    g.add_node("gather", gather)
    g.add_node("draft", draft)
    g.add_node("validate", validate)
    g.add_node("finalize", finalize)
    g.set_entry_point("gather")
    g.add_conditional_edges("gather", after_gather, {"draft": "draft", "finalize": "finalize"})
    g.add_conditional_edges("draft", after_draft, {"validate": "validate", "finalize": "finalize"})
    g.add_conditional_edges("validate", after_validate, {"draft": "draft", "finalize": "finalize"})
    g.add_edge("finalize", END)
    return g.compile()


def run_brief_agent(
    request: BriefRequest,
    llm: LLMClient,
    feedback_store: FeedbackStore | None = None,
    http_get: Callable[..., Any] | None = None,
    max_attempts: int = 3,
) -> BriefAgentResult:
    graph = build_brief_graph(llm, feedback_store, http_get, max_attempts)
    final = graph.invoke({"request": request})
    status = final.get("status", "failed")
    brief = final.get("brief") if status != "failed" else None
    return BriefAgentResult(
        status=status,
        brief=brief,
        issues=final.get("issues", []) if status != "failed" else [],
        attempts=final.get("attempts", 0),
        evidence=[e.to_dict() for e in final.get("evidence", [])],
        problems=final.get("problems", []),
        lessons_used=final.get("lessons", []),
        requires_human_approval=True,
        error=final.get("error"),
        research=final.get("research", {}),
    )
