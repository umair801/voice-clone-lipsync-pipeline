"""
Brief-alignment gate: does the finished clip actually say what the brief says?

The existing QA stage checks duration and face presence. Neither tells you
whether the clip says the right words. This gate transcribes the finished
clip (Whisper via Groq's OpenAI-compatible endpoint) and compares the
transcript with the brief's script and phrase rules.

What it measures, and what it does not:
- Word error rate (WER) and script coverage between the transcript and the
  script: catches dropped, garbled or substituted sentences.
- Required phrases present, banned phrases absent: catches a clip that
  skipped the call to action or said something the client forbids.
- It does NOT judge tone, delivery, visual quality or lip-sync accuracy.
- Numbers spoken as words but written as digits (or the reverse) count as
  mismatches; write numbers the way they are spoken in the script.

Honest failure modes:
- No Groq key configured: the result status is "skipped", never "passed".
- Transcription call fails: status "error", never "passed".
Both route the job to manual review in the long-form pipeline.
"""
from __future__ import annotations

import re
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Callable

import requests
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from core.brief import CreativeBrief
from core.config import settings
from core.logging import get_logger

logger = get_logger(__name__)

GROQ_TRANSCRIPTION_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
_WORD_RE = re.compile(r"[a-z0-9']+")


class TranscriptionError(Exception):
    """The transcription call itself failed (network, HTTP error, bad file)."""


class TranscriptionNotConfigured(TranscriptionError):
    """No transcription API key is configured."""


@dataclass
class BriefAlignmentResult:
    status: str  # "passed" | "failed" | "skipped" | "error"
    wer: float | None = None
    coverage: float | None = None
    missing_required: list[str] = field(default_factory=list)
    banned_found: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    transcript: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------- pure logic

def normalize_words(text: str) -> list[str]:
    return _WORD_RE.findall(text.lower().replace("’", "'"))


def word_error_rate(ref: list[str], hyp: list[str]) -> float:
    """Word-level Levenshtein distance divided by the reference length."""
    if not ref:
        return 0.0 if not hyp else 1.0
    prev = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, start=1):
        cur = [i] + [0] * len(hyp)
        for j, h in enumerate(hyp, start=1):
            cost = 0 if r == h else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
        prev = cur
    return prev[-1] / len(ref)


def script_coverage(ref: list[str], hyp: list[str]) -> float:
    """Fraction of reference words found in order in the hypothesis."""
    if not ref:
        return 1.0
    matcher = SequenceMatcher(a=ref, b=hyp, autojunk=False)
    matched = sum(block.size for block in matcher.get_matching_blocks())
    return matched / len(ref)


def phrase_present(phrase: str, hyp_words: list[str]) -> bool:
    words = normalize_words(phrase)
    if not words:
        return True
    n = len(words)
    return any(hyp_words[i : i + n] == words for i in range(len(hyp_words) - n + 1))


def evaluate_alignment(
    transcript: str,
    brief: CreativeBrief,
    max_wer: float | None = None,
    min_coverage: float | None = None,
) -> BriefAlignmentResult:
    max_wer = settings.alignment_max_wer if max_wer is None else max_wer
    min_coverage = settings.alignment_min_coverage if min_coverage is None else min_coverage

    ref = normalize_words(brief.script)
    hyp = normalize_words(transcript)
    wer = word_error_rate(ref, hyp)
    coverage = script_coverage(ref, hyp)
    missing = [p for p in brief.required_phrases if not phrase_present(p, hyp)]
    banned = [p for p in brief.banned_phrases if phrase_present(p, hyp)]

    notes: list[str] = []
    if wer > max_wer:
        notes.append(f"Word error rate {wer:.0%} is above the {max_wer:.0%} limit.")
    if coverage < min_coverage:
        notes.append(f"Only {coverage:.0%} of the script was spoken, below the {min_coverage:.0%} minimum.")
    if missing:
        notes.append(f"Required phrase(s) missing: {missing}")
    if banned:
        notes.append(f"Banned phrase(s) present: {banned}")

    ok = wer <= max_wer and coverage >= min_coverage and not missing and not banned
    return BriefAlignmentResult(
        status="passed" if ok else "failed",
        wer=round(wer, 3),
        coverage=round(coverage, 3),
        missing_required=missing,
        banned_found=banned,
        notes=notes,
        transcript=transcript,
    )


# ------------------------------------------------------------ transcription

def _to_speech_mp3(src: Path, dst: Path) -> None:
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src), "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", str(dst)]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise TranscriptionError(f"ffmpeg could not prepare audio from {src}: {exc}") from exc
    if result.returncode != 0 or not dst.exists():
        raise TranscriptionError(f"ffmpeg could not prepare audio from {src}: {result.stderr.strip()}")


@retry(
    retry=retry_if_exception_type((requests.exceptions.ConnectionError, requests.exceptions.Timeout)),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=8),
    reraise=True,
)
def _post_transcription(audio_path: Path, api_key: str, model: str) -> str:
    with open(audio_path, "rb") as fh:
        resp = requests.post(
            GROQ_TRANSCRIPTION_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            files={"file": (audio_path.name, fh, "audio/mpeg")},
            data={"model": model, "response_format": "json", "temperature": "0"},
            timeout=120,
        )
    if resp.status_code != 200:
        raise TranscriptionError(f"Transcription API returned HTTP {resp.status_code}: {resp.text[:300]}")
    try:
        return resp.json()["text"]
    except (ValueError, KeyError) as exc:
        raise TranscriptionError(f"Unexpected transcription response: {resp.text[:300]}") from exc


def transcribe_media(media_path: str | Path) -> str:
    api_key = settings.groq_api_key
    if not api_key:
        raise TranscriptionNotConfigured("GROQ_API_KEY is not set")
    with tempfile.TemporaryDirectory() as tmp:
        mp3 = Path(tmp) / "speech.mp3"
        _to_speech_mp3(Path(media_path), mp3)
        try:
            return _post_transcription(mp3, api_key, settings.groq_whisper_model)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
            raise TranscriptionError(f"Transcription API unreachable: {exc}") from exc


def run_brief_alignment(
    media_path: str | Path,
    brief: CreativeBrief,
    transcriber: Callable[[str | Path], str] = transcribe_media,
) -> BriefAlignmentResult:
    """Transcribe the finished clip and compare it with the brief."""
    try:
        transcript = transcriber(media_path)
    except TranscriptionNotConfigured as exc:
        logger.warning("Brief-alignment check skipped: %s", exc)
        return BriefAlignmentResult(
            status="skipped",
            notes=[f"Alignment check skipped, no transcription key configured ({exc})."],
        )
    except TranscriptionError as exc:
        logger.error("Brief-alignment transcription failed: %s", exc)
        return BriefAlignmentResult(status="error", notes=[f"Transcription failed: {exc}"])
    return evaluate_alignment(transcript, brief)
