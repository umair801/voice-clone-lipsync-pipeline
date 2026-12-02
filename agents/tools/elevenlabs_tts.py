"""
Script-to-speech for the brief-to-video path.

A creative brief contains the exact script. When nobody has recorded it yet, this
renders a read of the script with ElevenLabs text-to-speech. That read then goes
through the same pipeline as a recorded one (voice conversion, trim, lipsync,
checks).

Be clear about what this is: a synthetic read, not a human performance. It is
fine for turning an approved brief into a first video. For footage that has to
survive close scrutiny, record the read and use the speech-to-speech path.
"""
from __future__ import annotations

from pathlib import Path

from elevenlabs.client import ElevenLabs
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from core.config import settings
from core.logging import get_logger

logger = get_logger(__name__)

MAX_SCRIPT_CHARS = 5000  # one request; about five minutes of speech
DEFAULT_MODEL = "eleven_multilingual_v2"
OUTPUT_FORMAT = "mp3_44100_128"


class ScriptVoiceError(Exception):
    """The script could not be turned into audio. The message is safe to show the user."""


def _client(api_key: str | None) -> ElevenLabs:
    return ElevenLabs(api_key=api_key or settings.elevenlabs_api_key, timeout=90)


@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=15), retry=retry_if_exception_type(Exception), reraise=True)
def _convert(client, voice_id: str, text: str, model_id: str):
    return client.text_to_speech.convert(voice_id=voice_id, text=text, model_id=model_id, output_format=OUTPUT_FORMAT)


def synthesize_script(
    text: str,
    output_path: str | Path,
    voice_id: str | None = None,
    model_id: str = DEFAULT_MODEL,
    client=None,
) -> Path:
    """Write a spoken read of `text` to `output_path` (mp3) and return the path."""
    text = (text or "").strip()
    if not text:
        raise ScriptVoiceError("The brief has no script to read.")
    if len(text) > MAX_SCRIPT_CHARS:
        raise ScriptVoiceError(f"The script is {len(text)} characters; one read is limited to {MAX_SCRIPT_CHARS}. Shorten it or record the read yourself.")
    voice = voice_id or settings.script_read_voice_id or settings.elevenlabs_target_voice_id
    if not voice:
        raise ScriptVoiceError("No voice is configured for the script read (SCRIPT_READ_VOICE_ID or ELEVENLABS_TARGET_VOICE_ID).")
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        stream = _convert(client or _client(None), voice, text, model_id)
        with open(out, "wb") as fh:
            for chunk in stream:
                if chunk:
                    fh.write(chunk)
    except Exception as exc:  # noqa: BLE001 - surfaced as ScriptVoiceError
        logger.error("Script-to-speech failed: %s", exc)
        if out.exists() and out.stat().st_size == 0:
            out.unlink()
        raise ScriptVoiceError(f"Script-to-speech failed: {exc}") from exc
    if out.stat().st_size == 0:
        raise ScriptVoiceError("Script-to-speech produced an empty file.")
    logger.info("Wrote script read: %s (%d bytes, %d characters)", out.name, out.stat().st_size, len(text))
    return out
