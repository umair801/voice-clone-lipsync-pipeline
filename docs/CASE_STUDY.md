# Case Study: Voice-Clone Lipsync Pipeline

## Problem
Creators and agencies who publish recurring talking-head video lose hours to
re-recording, voice fixes and manual lipsync. Existing avatar tools start from a
photo, which looks synthetic. This project starts from the creator's own
recorded read and real footage of the speaker, and automates everything between
the two.

## What was built
**Single-clip pipeline (live demo).** Speech-to-speech voice conversion, lead-in
trim, video normalization, lipsync, automated QA, delivery. Orchestrated as a
LangGraph state graph behind a FastAPI service with job tracking, a watched
folder trigger and an invite-code web demo.

**Long-form video.** Reads longer than one lipsync generation are split at
silences, processed per segment, stitched, then checked for cross-segment
consistency (resolution, frame rate, audio sample rate, loudness) and for
alignment with the brief (transcript against script: word error rate, coverage,
required and banned phrases). A failed segment stops the job so later paid
generations are not submitted.

**Operations hub.** A creative brief agent (evidence in, structured brief out,
with reviewer feedback fed back into later briefs), a forecasting module
(demand, inventory, receivables), a supervisor that coordinates all three, a
human approval queue, signed webhook connectors into the client's own tools,
an ROI view, and an operations console.

## Results that are verified
- Automated test suite: 300+ tests passing.
- QA found and fixed two real failure modes during testing: mouth motion during
  near-silence at the start of a clip (fixed with a trim stage, confirmed with
  audio measurements) and sideways output from a misread rotation tag (fixed by
  baking rotation into the pixels before lipsync).
- Forecasting, on synthetic sample data labelled as synthetic: the best model
  cut WAPE by 37.5% versus a naive baseline on held-out windows, and a random
  series correctly received no improvement claim.

## Design decisions
- **Honest checks.** A check that cannot run reports skipped, never passed.
- **Human in the loop.** Every output creates an approval item and the run
  stops. A video is never generated from a brief nobody approved.
- **Spend control.** Routing is a fixed plan, not a model call. Resuming a run
  never repeats finished steps, so it cannot trigger a second paid generation.
- **ROI without invention.** Cost appears only where a price is configured and
  the quantity was measured. Time saved comes only from baselines the operator
  enters, and is labelled an assumption.

## Known limits
- Needs real reference footage of the speaker. Not a photo-to-avatar tool.
- QA checks duration and face presence. It does not judge lip-sync accuracy or
  subtle visual quality. Cross-segment checks do not measure colour drift or
  whether the person looks the same.
- The brief agent and the alignment check are covered by automated tests with
  fake clients. A live run needs model and transcription API keys.
- Forecasting claims come from backtests only. Intermittent demand is flagged
  with no claim and no intermittent method is implemented. The sample results
  are not a result for any real business.
- Native CRM or accounting integrations are done per client, typically as an
  n8n flow listening on a webhook connector.

## Stack
Python, LangGraph, FastAPI, ffmpeg, numpy, Docker, Railway.
