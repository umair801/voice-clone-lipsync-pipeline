"""Brief to video: an approved brief's script is read aloud and runs through the video pipeline."""
import io
import json

import pytest
from fastapi.testclient import TestClient

import api.hub as hub_api
from agents.tools.elevenlabs_tts import MAX_SCRIPT_CHARS, ScriptVoiceError, synthesize_script
from core.config import settings
from hub.supervisor import HubError
from tests.hub_helpers import BRIEF_REQ, make_hub

KEY = {"X-API-Key": "test-key"}


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "pipeline_api_key", "test-key")
    monkeypatch.setattr(settings, "hub_allow_open_access", False)
    monkeypatch.setattr("hub.connectors.is_public_url", lambda u: True)
    hub, hooks = make_hub(tmp_path, monkeypatch)
    from main import app
    app.dependency_overrides[hub_api.get_services] = lambda: hub
    client = TestClient(app)
    yield client, hub, hooks
    app.dependency_overrides.clear()


def ref_video():
    return {"reference_video": ("ref.mp4", io.BytesIO(b"fakevideo"), "video/mp4")}


def approve(client, run_id, step):
    item = [a for a in client.get("/hub/approvals", headers=KEY).json()["items"] if a["run_id"] == run_id and a["step"] == step][0]
    r = client.post(f"/hub/approvals/{item['id']}/decision", headers=KEY, json={"decision": "approved", "reviewer": "ana"})
    assert r.status_code == 200, r.text


def approved_brief_run(client):
    run_id = client.post("/hub/runs/brief", headers=KEY, json=BRIEF_REQ).json()["run_id"]
    approve(client, run_id, "brief_review")
    return run_id


def test_approved_brief_script_is_read_aloud_and_fed_to_the_video_run(ctx):
    client, hub, hooks = ctx
    brief_run = approved_brief_run(client)
    r = client.post("/hub/runs/video", headers=KEY, files=ref_video(), data={"brief_run_id": brief_run, "script_voice": "true"})
    assert r.status_code == 202, r.text
    run = hub.runs.get(r.json()["run_id"])
    assert hooks.reads == ["one two three four five"]
    call = hooks.video_calls[0]
    assert call["source_audio_path"].endswith("script_read.mp3") and call["brief"] is not None  # the result is checked against the brief
    result = run["steps"]["video"]["result"]
    assert result["voice_source"] == "script_read" and run["status"] == "awaiting_approval"
    assert "audio_path" not in json.dumps(client.get(f"/hub/runs/{run['run_id']}", headers=KEY).json())  # no server paths leak


def test_pipeline_reads_nothing_until_the_brief_is_approved(ctx):
    client, hub, hooks = ctx
    r = client.post("/hub/runs/video", headers=KEY, files=ref_video(), data={"brief_request": json.dumps(BRIEF_REQ), "script_voice": "true"})
    run_id = r.json()["run_id"]
    assert hub.runs.get(run_id)["status"] == "awaiting_approval" and hooks.reads == [] and hooks.video_calls == []
    approve(client, run_id, "brief_review")
    assert hooks.reads == ["one two three four five"] and len(hooks.video_calls) == 1
    assert hub.runs.get(run_id)["steps"]["video_review"]["status"] == "awaiting_approval"


def test_exactly_one_voice_source_is_required(ctx):
    client, _, hooks = ctx
    brief_run = approved_brief_run(client)
    audio = {"source_audio": ("read.wav", io.BytesIO(b"RIFFfake"), "audio/wav"), **ref_video()}
    both = client.post("/hub/runs/video", headers=KEY, files=audio, data={"brief_run_id": brief_run, "script_voice": "true"})
    neither = client.post("/hub/runs/video", headers=KEY, files=ref_video(), data={"brief_run_id": brief_run})
    no_brief = client.post("/hub/runs/video", headers=KEY, files=ref_video(), data={"script_voice": "true"})
    assert [both.status_code, neither.status_code, no_brief.status_code] == [400, 400, 400]
    assert hooks.reads == [] and hooks.video_calls == []


def test_script_voice_cannot_use_an_unapproved_brief(ctx):
    client, _, hooks = ctx
    run_id = client.post("/hub/runs/brief", headers=KEY, json=BRIEF_REQ).json()["run_id"]  # waiting for approval
    r = client.post("/hub/runs/video", headers=KEY, files=ref_video(), data={"brief_run_id": run_id, "script_voice": "true"})
    assert r.status_code == 400 and "not been approved" in r.json()["detail"]
    assert hooks.reads == []


def test_supervisor_rejects_inconsistent_video_requests(ctx):
    _, hub, _ = ctx
    base = {"video_path": "v.mp4", "output_dir": "out"}
    for video in [{**base}, {**base, "audio_path": "a.mp3", "script_voice": True}]:
        with pytest.raises(HubError):
            hub.supervisor.create_run({"brief": BRIEF_REQ, "video": video})
    with pytest.raises(HubError):
        hub.supervisor.create_run({"video": {**base, "script_voice": True}})


def test_failed_script_read_fails_the_step_before_any_paid_lipsync(ctx):
    client, hub, hooks = ctx
    hooks.script_error = "ElevenLabs is unavailable"
    brief_run = approved_brief_run(client)
    run_id = client.post("/hub/runs/video", headers=KEY, files=ref_video(), data={"brief_run_id": brief_run, "script_voice": "true"}).json()["run_id"]
    run = hub.runs.get(run_id)
    assert run["status"] == "failed" and "ElevenLabs is unavailable" in run["steps"]["video"]["error"]
    assert hooks.video_calls == []
    roi = client.get("/hub/roi?include_synthetic=true", headers=KEY).json()
    assert roi["workflows"]["video"]["usage"]["lipsync_generations"] == 0


def test_script_characters_are_measured_and_flagged_as_unpriced(ctx):
    client, _, _ = ctx
    brief_run = approved_brief_run(client)
    client.post("/hub/runs/video", headers=KEY, files=ref_video(), data={"brief_run_id": brief_run, "script_voice": "true"})
    video = client.get("/hub/roi?include_synthetic=true", headers=KEY).json()["workflows"]["video"]
    assert video["usage"]["tts_characters"] == len("one two three four five")
    assert any("script-to-speech are not priced" in e for e in video["cost"]["excluded"])


# ------------------------------------------------------------ the TTS module
class FakeTTS:
    def __init__(self, chunks=(b"abc", b"", b"def"), error=None):
        self.chunks, self.error, self.calls = chunks, error, []
        self.text_to_speech = self

    def convert(self, **kw):
        self.calls.append(kw)
        if self.error:
            raise self.error
        return iter(self.chunks)


def test_synthesize_writes_audio_with_the_configured_voice(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "script_read_voice_id", None)
    monkeypatch.setattr(settings, "elevenlabs_target_voice_id", "target-voice")
    fake = FakeTTS()
    out = synthesize_script("  Hello there.  ", tmp_path / "a" / "read.mp3", client=fake)
    assert out.read_bytes() == b"abcdef" and fake.calls[0]["voice_id"] == "target-voice" and fake.calls[0]["text"] == "Hello there."
    monkeypatch.setattr(settings, "script_read_voice_id", "read-voice")
    synthesize_script("Hi.", tmp_path / "b.mp3", client=fake)
    assert fake.calls[1]["voice_id"] == "read-voice"


@pytest.mark.parametrize("text", ["", "   ", "x" * (MAX_SCRIPT_CHARS + 1)])
def test_synthesize_refuses_empty_or_oversized_scripts(tmp_path, text):
    fake = FakeTTS()
    with pytest.raises(ScriptVoiceError):
        synthesize_script(text, tmp_path / "r.mp3", client=fake)
    assert fake.calls == []


def test_synthesize_wraps_api_errors_and_empty_output(tmp_path, monkeypatch):
    monkeypatch.setattr("agents.tools.elevenlabs_tts._convert.retry.wait", lambda *_: 0, raising=False)
    from tenacity import wait_none
    monkeypatch.setattr("agents.tools.elevenlabs_tts._convert.retry.wait", wait_none())
    with pytest.raises(ScriptVoiceError, match="Script-to-speech failed"):
        synthesize_script("Hello.", tmp_path / "e.mp3", client=FakeTTS(error=RuntimeError("quota exceeded")))
    assert not (tmp_path / "e.mp3").exists()
    with pytest.raises(ScriptVoiceError, match="empty"):
        synthesize_script("Hello.", tmp_path / "z.mp3", client=FakeTTS(chunks=(b"",)))
