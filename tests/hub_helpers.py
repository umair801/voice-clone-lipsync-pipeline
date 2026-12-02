"""Shared fakes for hub tests: no network, no paid calls, no real media."""
from __future__ import annotations

from tenacity import wait_none

import hub.supervisor as sup
from core.brief import CreativeBrief
from hub.brief_agent import BriefAgentResult
from hub.services import build_services

BRIEF_REQ = {"goal": "Launch the spring campaign", "product": "Widget", "target_seconds": 30}
RUN_ID = "11111111-2222-4333-8444-555555555555"


class FakeLLM:
    usage = None  # plain client: calls counted, tokens unknown

    def complete(self, system, user, max_tokens=2000):  # never used: run_brief_agent is faked
        return "{}"


class Hooks:
    """Records what the supervisor asked the (faked) paid services to do."""

    def __init__(self):
        self.brief_calls = 0
        self.video_calls: list[dict] = []
        self.posts: list[tuple[str, dict]] = []
        self.brief_status = "ready_for_review"
        self.brief_error = None
        self.video_status = "ready_for_review"
        self.video_error = None
        self.segments = 3
        self.raise_in_brief = None
        self.reads: list[str] = []  # scripts the (faked) script-to-speech was asked to read
        self.script_error = None

    def script_reader(self, text, out):
        from agents.tools.elevenlabs_tts import ScriptVoiceError
        self.reads.append(text)
        if self.script_error:
            raise ScriptVoiceError(self.script_error)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"fake-mp3")
        return out

    def post(self, url, body, headers, timeout):
        import json
        self.posts.append((headers["X-Hub-Event"], json.loads(body)))
        return 200

    def events(self):
        return [e for e, _ in self.posts]

    def video_runner(self, **kw):
        self.video_calls.append(kw)
        segs = [{"index": i, "start_s": i * 10.0, "end_s": i * 10.0 + 10, "status": "done", "error": None} for i in range(self.segments)]
        return {
            "status": self.video_status, "error": self.video_error, "error_stage": None,
            "final_output_path": kw["output_dir"] + "/final.mp4" if self.video_status != "failed" else None,
            "plan_notes": [], "segments": segs, "consistency": {"ok": True, "issues": []},
            "alignment": {"status": "passed", "wer": 0.05, "coverage": 0.9}, "checks_skipped": [],
        }


def fake_brief_agent(hooks: Hooks):
    def run(request, llm, feedback, http_get=None):
        hooks.brief_calls += 1
        if hooks.raise_in_brief:
            raise hooks.raise_in_brief
        if hooks.brief_status == "failed":
            return BriefAgentResult(status="failed", attempts=2, error=hooks.brief_error or "model unavailable")
        brief = CreativeBrief(title="Spring launch", key_message="Fast", cta="Buy now", script="one two three four five")
        return BriefAgentResult(status=hooks.brief_status, brief=brief, attempts=1)
    return run


def make_hub(tmp_path, monkeypatch, hooks: Hooks | None = None):
    hooks = hooks or Hooks()
    monkeypatch.setattr(sup, "run_brief_agent", fake_brief_agent(hooks))
    hub = build_services(tmp_path, llm_factory=FakeLLM, video_runner=hooks.video_runner, post=hooks.post, wait=wait_none(), script_reader=hooks.script_reader)
    return hub, hooks
