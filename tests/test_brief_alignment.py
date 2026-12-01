import media_helpers  # noqa: F401  (sets default env before core.config loads)

from agents.tools.brief_alignment import (
    TranscriptionError,
    TranscriptionNotConfigured,
    evaluate_alignment,
    normalize_words,
    phrase_present,
    run_brief_alignment,
    script_coverage,
    word_error_rate,
)
from core.brief import CreativeBrief

SCRIPT = "Welcome to Acme. Our new plan saves you two hours every week. Book a demo today."


def make_brief(**overrides):
    data = {"title": "t", "script": SCRIPT, "required_phrases": ["book a demo"], "banned_phrases": ["guaranteed"]}
    data.update(overrides)
    return CreativeBrief(**data)


def test_normalize_handles_case_punctuation_and_curly_apostrophe():
    assert normalize_words("Don’t STOP, believing!") == ["don't", "stop", "believing"]


def test_word_error_rate_basic_cases():
    ref = normalize_words("one two three four")
    assert word_error_rate(ref, ref) == 0.0
    assert word_error_rate(ref, normalize_words("one two four")) == 0.25
    assert word_error_rate([], []) == 0.0
    assert word_error_rate([], ["x"]) == 1.0


def test_script_coverage_counts_ordered_matches_only():
    ref = normalize_words("a b c d")
    assert script_coverage(ref, normalize_words("a b c d")) == 1.0
    assert script_coverage(ref, normalize_words("a b")) == 0.5
    assert script_coverage(ref, normalize_words("d c b a")) == 0.25


def test_phrase_present_matches_whole_word_sequences():
    hyp = normalize_words("please book a demo today")
    assert phrase_present("Book a demo", hyp)
    assert not phrase_present("book demo", hyp)


def test_perfect_transcript_passes():
    result = evaluate_alignment(SCRIPT, make_brief())
    assert result.status == "passed"
    assert result.wer == 0.0 and result.coverage == 1.0


def test_dropped_call_to_action_fails_on_required_phrase_and_coverage():
    transcript = "Welcome to Acme. Our new plan saves you two hours every week."
    result = evaluate_alignment(transcript, make_brief())
    assert result.status == "failed"
    assert result.missing_required == ["book a demo"]
    assert any("Required phrase" in n for n in result.notes)


def test_banned_phrase_fails_even_with_otherwise_perfect_script():
    brief = make_brief(script=SCRIPT + " Results are guaranteed.", banned_phrases=["guaranteed"])
    result = evaluate_alignment(brief.script, brief)
    assert result.status == "failed"
    assert result.banned_found == ["guaranteed"]


def test_garbled_transcript_fails_on_wer():
    result = evaluate_alignment("welcome acme plan hours demo", make_brief())
    assert result.status == "failed"
    assert result.wer > 0.25


def test_missing_key_is_skipped_not_passed():
    def no_key(_):
        raise TranscriptionNotConfigured("GROQ_API_KEY is not set")

    result = run_brief_alignment("any.mp4", make_brief(), transcriber=no_key)
    assert result.status == "skipped"


def test_transcription_failure_is_error_not_passed():
    def broken(_):
        raise TranscriptionError("HTTP 500")

    result = run_brief_alignment("any.mp4", make_brief(), transcriber=broken)
    assert result.status == "error"
    assert "HTTP 500" in result.notes[0]


def test_injected_transcriber_result_is_evaluated():
    result = run_brief_alignment("any.mp4", make_brief(), transcriber=lambda _: SCRIPT)
    assert result.status == "passed"
