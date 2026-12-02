# Voice-Clone Lipsync Pipeline

Voice-clone + lipsync content automation. Takes a creator's own recorded
read, corrects its delivery through a voice-clone conversion, and fuses
the corrected audio onto real reference video footage of the speaker,
producing a finished, lip-synced clip with no manual editing between
steps.

This is not a face-generation or deepfake-from-photo tool. It requires
real reference footage of the person speaking. That's a deliberate design
choice: it's what gives the output legitimacy over photo-based avatar
tools, at the cost of needing a short video recording up front rather than
a single still image.

## How it works

```
raw audio read  ──┐
                   ├─► voice conversion ──► trim lead-in ──► normalize video ──► lipsync ──► QA check ──► finished clip
reference video ──┘
```

1. **Voice conversion**: the creator's own raw recorded read is run
   through a speech-to-speech voice-clone conversion (same words, same
   delivery, corrected voice characteristics). This is speech-to-speech,
   not text-to-speech. It starts from the creator's real performance.
2. **Trim lead-in**: any quiet, non-speech audio at the very start of
   the converted track (room tone, breath, near-silence) is detected and
   cut before the audio reaches the lipsync stage. This closes a real
   failure mode found during testing: the lipsync provider rendered
   continuous mouth motion through a quiet lead-in as if it were speech,
   producing a visible mouth/audio mismatch in the first ~1-2 seconds of
   a clip. See Known Constraints below for what this does and doesn't
   guarantee.
3. **Video normalization**: the reference video is re-encoded so any
   rotation metadata is baked into the actual pixels before it reaches the
   lipsync stage. This closes a real, non-obvious failure mode found
   during testing: a video's rotation tag was sometimes misread by the
   lipsync provider, producing a correctly-processed but sideways output.
   Normalizing removes the ambiguity up front rather than hoping it's
   read correctly.
4. **Lipsync**: the corrected audio is fused onto the normalized
   reference video via a commercial lipsync API.
5. **QA check**: the finished output's duration is automatically
   compared against the reference video's duration, and a sample of
   frames is checked for a detectable face (catching a gross failure:
   the provider returning a blank, corrupted, or wildly wrong clip). A
   failure on either check flags the job for manual review instead of
   silently shipping a bad result. Neither check judges lip-sync accuracy
   or subtle visual quality. See Known Constraints below.
6. **Delivery**: the finished clip and a full job record (what
   succeeded, what failed, at which stage, and why) are written to disk
   and available via the API.

Every stage's failure is caught, logged, and attached to the job's status:
a failed voice conversion, a lipsync provider rejection, or a QA flag
all produce a specific, inspectable reason rather than a silent bad
output or a generic error.

## Requirements

- Python 3.10+
- [ffmpeg](https://ffmpeg.org/) and `ffprobe` on `PATH` (used for video
  normalization and QA duration checks)
- An API key for a speech-to-speech voice-clone provider, with a cloned
  or chosen target voice already set up on that account
- An API key for a commercial lipsync API

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env
# fill in your API keys and target voice ID in .env
```

See `.env.example` for every configuration value, what it does, and its
default.

## Running it

### As a one-off script

```python
from agents.orchestrator import run_pipeline

final_state = run_pipeline(
    job_id="my-first-job",
    source_audio_path="my_read.mp3",
    reference_video_path="my_reference_clip.mp4",
    output_dir="job_outputs/my-first-job",
)
print(final_state["status"])       # "completed" | "needs_review" | "failed"
print(final_state.get("error"))    # populated only if status == "failed"
```

### As an API server

```bash
uvicorn main:app --host 0.0.0.0 --port 8000
```

Submit a job:

```bash
curl -X POST http://localhost:8000/jobs \
  -F "source_audio=@my_read.mp3;type=audio/mpeg" \
  -F "reference_video=@my_reference_clip.mp4;type=video/mp4"
# -> {"job_id": "...", "status": "queued"}
```

Check its status:

```bash
curl http://localhost:8000/jobs/<job_id>
```

A job's `status` moves through `queued → converting_voice_done →
normalizing_video_done → lipsyncing_done → qa_passed → completed`, or
lands on `needs_review` (finished, but the QA check wants a human look) or
`failed` (with `error` and `error_stage` telling you exactly what broke
and where).

### Via the public demo frontend

A single-page demo lives at `frontend/index.html`, served by the API
itself at `/` (no separate frontend server or build step). A visitor
uploads their own read + reference video and an invite code, and gets
the finished clip back in-browser once the pipeline completes.

Access is gated by one-time invite codes rather than open to anyone:

```bash
# Generate a code to hand to a client (requires DEMO_ADMIN_KEY set in .env)
curl -X POST http://localhost:8000/demo/admin/codes \
  -H "Content-Type: application/json" \
  -H "X-Admin-Key: $DEMO_ADMIN_KEY" \
  -d '{"label": "acme corp - upwork proposal"}'
# -> {"code": "AB12-CD34-EF56", ...}
```

Each code is single-use; the frontend submits it as `X-Invite-Code` on
`POST /demo/jobs`, which shares the same upload/pipeline-execution code
as the internal `POST /jobs` (via `core/job_runner.py`) but is validated
against an invite code instead of `X-API-Key`.

**Phase 2 - paid access for visitors without a code:**

```bash
# Frontend calls this, then redirects the browser to the returned URL
curl -X POST http://localhost:8000/demo/checkout
# -> {"checkout_url": "https://checkout.stripe.com/...", "session_id": "cs_..."}
```

Stripe redirects back to `PUBLIC_BASE_URL/?payment_session=<id>` on
success; the frontend picks that up and submits it as
`X-Payment-Session` instead of `X-Invite-Code` on `POST /demo/jobs`.
Payment is verified server-side by retrieving the Checkout Session
directly from Stripe (`core/payments.py`), not by trusting the redirect
alone or a webhook - `POST /demo/stripe/webhook` exists but is audit
logging only, not the access gate. One payment redeems exactly once
(`core/payment_store.py`), and redemption happens atomically before the
upload is processed (closing a real race where two concurrent requests
for the same session could otherwise both start a billable run off one
payment) - if the upload itself is then rejected, the session is
released back rather than burned on a fixable mistake.

Built against Stripe's REST API directly via `requests`, not the
official `stripe` SDK - the SDK showed intermittent SSL connection
failures on the machine this was developed on that plain `requests`
didn't; see `core/payments.py`'s docstring for the full story. Worth
re-verifying once this is deployed to Railway, since that's a different
network path.

### Automatically, via a watched folder

Drop a matching pair of files into the folder set by `INCOMING_DIR` (e.g.
`incoming/myjob_audio.mp3` and `incoming/myjob_video.mp4`; the shared
name before `_audio`/`_video` is what pairs them). A background poller
picks up the pair, submits it as a job automatically, and moves the
source files into `incoming/processed/` once picked up. No manual
submission step needed for a recurring/scheduled content pipeline.

## Long-form video, briefs, forecasting and the operations hub

Beyond the single-clip pipeline, the project includes an operations layer for
longer videos and the work around them. Everything below sits behind a
human approval step: nothing counts as delivered until a person approves it.

### Long-form video

A read longer than one lipsync generation allows is split at silences (never
mid-word), each segment goes through the single-clip pipeline, and the results
are stitched. Two extra checks run on the stitched clip:

- **Cross-segment consistency**: resolution, frame rate, audio sample rate and
  loudness are compared across the raw segments before stitching, so a bad
  mismatch is reported, not hidden by the fix. It does not measure colour
  drift, lighting changes or whether the person looks the same.
- **Brief alignment**: the finished clip is transcribed and compared with the
  brief's script. It reports word error rate, script coverage, missing
  required phrases and banned phrases heard. It does not judge tone, delivery
  or lip-sync accuracy.

A failed segment stops the job at once, so later paid generations are not
submitted. A check that could not run (for example no transcription key) is
reported as skipped, never as passed.

### Creative brief agent

Market research notes and public URLs go in; a structured creative brief comes
out (title, audience, key message, script, call to action, sources). The agent
refuses to write a brief without evidence, requires every cited source to be
one of the provided evidence items, checks the script length against the
target runtime, and enforces required and banned phrases in code, not only in
the prompt. A reviewer's rejections and comments are stored and fed back as
lessons for later briefs. The result is never auto-approved.

#### Web research and script voice

- **Web research** (optional per brief, `web_research: true`): the agent runs
  Claude's server-side web search, keeps only findings a cited page supports
  (page URL and excerpt are stored as evidence), and records the queries it
  chose. Searches are capped per run (`max_web_searches`, 1 to 8), counted
  from the API's own usage report, and priced only if
  `WEB_SEARCH_PRICE_PER_1000_USD` is set. Web search must be enabled for the
  organisation in the Anthropic Console. A brief built on one run of web
  search is one run's evidence, not market research; the approval gate is
  where a person checks it.
- **Script voice** (`script_voice=true` on `POST /hub/runs/video`): after the
  brief is approved, its script is read aloud with ElevenLabs text to speech
  (`SCRIPT_READ_VOICE_ID`, falling back to `ELEVENLABS_TARGET_VOICE_ID`) and
  that audio feeds the same long-form pipeline. It is a synthetic read, not a
  person's performance, and is labelled that way in the run. Nothing is read
  aloud or sent to lipsync before approval. The recorded-read path (voice
  conversion of the creator's own read) is unchanged and remains the
  higher-quality option.

### Forecasting, inventory and receivables

Pure numpy, no black-box service. Demand series are forecast with several
classical models, selected on one window and judged on a later held-out
window against a naive baseline (WAPE and bias, no look-ahead, with an
embargo between the two windows).

- A claim such as "cut WAPE by X% versus naive" is made only when the
  held-out result supports it. Otherwise the report says the model is no
  better than naive. Intermittent demand is flagged with no claim, and no
  intermittent-demand method (for example Croston) is implemented.
- Prediction intervals are scored on the held-out window. If coverage falls
  clearly short of target, the shipped intervals are widened by the smallest
  factor that reaches it. The raw coverage is always reported next to the
  widened one, and the widened figure is labelled as tuned on the same
  origins, so it is not an independent check.
- Inventory: safety stock from the forecast error over the lead time,
  reorder point and order quantity (EOQ), for SKUs you give stock levels for.
- Receivables: aging, DSO, a late-payment risk model scored against a base
  rate on a time split, and a weekly cash projection with a collections-slip
  stress scenario.

The built-in sample data is **synthetic** and labelled as such everywhere
(CSV marker, report field, console badge). On it, the seasonal series' best
model cut WAPE by 37.5% versus naive on held-out origins, while the random
walk series correctly received no claim. That shows the method behaves
honestly. It is not a result for any real business.

CSV formats are validated row by row, with errors that name the row.

### Supervisor, approvals and connectors

A LangGraph supervisor coordinates the brief agent, long-form video and
forecasting. Routing is a fixed plan, not a model call, so every run is
auditable and spend is predictable.

- Every output creates an approval item and the run stops. A video is never
  generated from a brief nobody approved.
- Resuming a run never repeats finished steps, so it cannot trigger a second
  paid generation. A failed step is retried only when a person asks.
- Runs, approvals, metrics and connectors persist to files. After a restart,
  a run that was mid-step is marked failed and can be retried on purpose.
- Webhook connectors send approved work to the client's tools. Anything that
  accepts a webhook works (n8n, Make, Zapier, Slack incoming webhooks, a CRM
  automation, your own service). Bodies are HMAC-SHA256 signed
  (`X-Hub-Signature-256`), URLs must be HTTPS and resolve to public addresses
  (checked when added and again when sending), redirects are not followed,
  network errors, 5xx and 429 are retried, and every delivery is logged.
  Native CRM or accounting integrations are not built in; they are done per
  client, typically as an n8n flow listening on a connector.

#### Inbound webhooks and approval alerts

Another app can start a brief run: create a source in the console (Setup tab)
or with `POST /hub/inbound-sources`, which returns a secret once. Then send
JSON brief fields to `POST /hub/inbound/{source}` signed with
`X-Hub-Signature-256: sha256=<HMAC-SHA256 of the raw body>` (the same scheme
the outgoing connectors use). Unknown source, disabled source and bad
signature all get the same 401. Bodies are capped at 64 KB, each source has an
hourly cap, and a repeated request (same `Idempotency-Key` header, or same
body) within 24 hours returns the original run instead of starting a second
one. The run waits at the approval gate like any other, and an
`approval.requested` event goes to the connectors, so the team is told when
something needs a decision. No payloads are stored in the event log.

```bash
BODY='{"goal":"Launch brief for the spring range","research_notes":"..."}'
SIG=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$SECRET" | sed 's/^.* //')
curl -X POST "$HOST/hub/inbound/crm-leads" -H "Content-Type: application/json" \
  -H "X-Hub-Signature-256: sha256=$SIG" -d "$BODY"
```

### ROI, measured and assumed kept apart

The ROI view is computed from recorded runs: run counts, completion and
approval rates, durations, quality results, model tokens (as reported by the
API) and lipsync generations. Two things are deliberately not invented:

- **Cost** appears only where a price is configured and the quantity was
  measured (model tokens, web searches, lipsync generations). Voice
  conversion, script-to-speech characters and transcription are counted or
  left out, and the view says which.
- **Time saved** is computed only from baselines you enter ("minutes to do
  this by hand", "minutes to review it") and is labelled an operator
  assumption.

Runs on synthetic data are excluded by default.

### Operations console

Open `/console.html` on the running server. Tabs: Briefs, Long-form video,
Forecasting, Approvals, ROI and Setup (connectors, inbound sources, delivery
log, which keys are configured). Each run has an agent trace showing which
step ran, its status, time and error. Enter the same value as `PIPELINE_API_KEY`; it is kept for
the browser tab only. The public demo at `/` is separate and unchanged.

### Hub API

All routes need the `X-API-Key` header. If `PIPELINE_API_KEY` is unset the hub
answers 503, because these routes spend model and lipsync credits
(`HUB_ALLOW_OPEN_ACCESS=true` opens it for local development only).
Interactive docs are at `/docs`.

| Route | Purpose |
|---|---|
| `GET /hub/status` | which keys are configured, counts (no secrets) |
| `POST /hub/runs/brief` | draft a creative brief |
| `POST /hub/runs/video` | long-form video (multipart): a recorded read, or `script_voice` to read an approved brief aloud |
| `POST /hub/runs/forecast` | forecast, inventory, receivables (CSV upload or sample) |
| `GET /hub/runs`, `GET /hub/runs/{id}` | run list and detail |
| `POST /hub/runs/{id}/retry` | retry one failed step |
| `GET /hub/runs/{id}/output` | the finished video, for review |
| `GET /hub/approvals`, `POST /hub/approvals/{id}/decision` | the review queue |
| `GET/POST/DELETE /hub/inbound-sources`, `GET /hub/inbound-events` | manage webhook sources that may start briefs |
| `POST /hub/inbound/{source}` | inbound webhook (signed with the source secret, not `X-API-Key`) |
| `GET/POST/DELETE /hub/connectors`, `POST /hub/connectors/{name}/test`, `GET /hub/deliveries` | webhook connectors |
| `GET /hub/roi`, `GET/PUT /hub/roi/baselines` | ROI summary and baselines |
| `GET /hub/feedback` | stored reviewer lessons |

### Running with Docker

```bash
cp .env.example .env      # fill in keys, set PIPELINE_API_KEY
docker compose up --build
```

The image (`deploy/Dockerfile`) installs ffmpeg, runs as a non-root user and
keeps all writable data under `/data` (mounted as a volume). Run a single
replica with a single worker: runs, approvals and metrics are stored in files
with in-process locks.

## Known constraints (read before promising a client anything)

- **Lipsync quality depends heavily on the reference footage.**
  Front-facing, well-lit, minimal head movement performs best. This
  pipeline was explicitly tested against a deliberately compromised
  clip (off-angle, busier background) and did *not* clearly show worse
  results than the clean baseline in that one test; that is one data
  point, not a guarantee. Don't promise universal reliability from a
  single test; budget for review and, if needed, a reshoot on
  difficult footage.
- **A "COMPLETED" status from the lipsync provider is not the same as a
  good result.** The provider can return success while the output has a
  subtle sync or blending issue. This was found for real during testing:
  the budget lipsync model (`lipsync-2`) produced a small, intermittent
  mouth/jaw-boundary artifact on one clip, confirmed by comparing the
  output against the source footage at the same timestamp; not visible
  in a single still frame, only on close inspection. Re-running the same
  clip on the higher-quality model (`lipsync-2-pro`) resolved it, and
  that was confirmed on a second, different clip. Use `lipsync-2` for
  iteration and `lipsync-2-pro` for anything a client will watch closely.
  The automated QA checks (duration match, face-presence sampling) do not
  catch this class of artifact; they catch gross failures, not subtle
  blending issues. A human should review the output before it ships to a
  client or goes live, especially for the first several runs against new
  footage.
- **A quiet lead-in was found causing visible mouth motion before any real
  speech.** Found during Day 6 QA on real test clips (three different
  clips, all confirmed affected): the lipsync provider does not appear to
  distinguish true digital silence from quiet-but-nonzero audio (room
  tone, breath) at the start of a track, and renders continuous mouth
  motion through it as if it were speech. Fixed with an automated
  pre-processing step (`agents/tools/audio_trim.py`) that detects and
  trims a leading quiet block from the converted audio before it reaches
  the lipsync API, run on every job. Verified two ways: on the input side,
  the trimmed audio opens directly on the real speech onset with no
  clipping; and against a real re-generation through the actual lipsync
  API with the trimmed audio, where the output's own mouth motion now
  tracks the ~100ms-scale timing of the real audio instead of the
  original ~1.9s mismatch. A full-attention watch with sound on that
  re-generated clip is still the final human confirmation step, same as
  every other clip this pipeline produces. One documented limitation:
  the detector only trims a
  single contiguous quiet block, so a brief loud blip (a click, an early
  breath spike) inside what should be the lead-in would stop detection
  early and leave some residual quiet audio untrimmed. Not observed in
  this project's actual audio so far, but worth knowing before assuming
  this is bulletproof against every possible source read. As with the
  jaw/mouth-boundary artifact above, review the first several seconds of
  new footage before it ships.
- **This pipeline does not have audio-listening capability built in.**
  The automated checks are visual/structural (duration, orientation,
  frame-level sanity). Final confirmation that the lip movement actually
  matches the words requires a person watching the clip with sound.
- **Multiple takes are normal.** First-pass perfection isn't realistic;
  budget 2-3 iteration passes per clip as a fair standard.
- **Job storage is in-memory only in this version**: job status/results
  are lost on server restart. This is a documented, intentional scope
  choice for the current build, not an oversight; swapping in a
  persistent store (e.g. Supabase/Postgres) is a contained change behind
  the `JobStore` interface in `core/job_store.py`.
- **API authentication is optional, off by default.** Set
  `PIPELINE_API_KEY` in `.env` and every `POST /jobs` request must
  include a matching `X-API-Key` header (checked with a constant-time
  comparison), or it's rejected with 401 before a job is created or any
  external API is called. Unset by default so local dev keeps working
  without extra setup, set it before exposing this server beyond
  localhost. It's a single shared secret, not per-user auth; adequate for
  a single-operator tool, not a multi-tenant deployment.
- **Uploads are capped at `MAX_UPLOAD_BYTES`** (100MB by default),
  enforced against actual bytes streamed to disk, not a client-supplied
  header. An oversized upload is rejected with 413, nothing is written to
  disk beyond the cap, and a rejected upload cleans up after itself, no
  orphaned job record or partial input directory left behind. The upload
  streaming itself runs off the event loop (via `run_in_threadpool`), so
  one large upload in progress doesn't stall other in-flight requests,
  including `/health`.
- **The public demo frontend (`/`) has no rate limiting beyond one job
  per invite code.** Each real job costs real ElevenLabs/Sync Labs
  money; a leaked or guessed admin key would let someone mint unlimited
  free codes. `DEMO_ADMIN_KEY` must be a real random secret before this
  is deployed anywhere public, and codes should be issued individually,
  not in bulk, until Phase 2's Stripe-gated public path replaces the
  need to hand out codes at all.
- **The paid path (Phase 2) has no rate limiting either, and card fraud
  (stolen-card testing, chargebacks) is a real risk on any public
  Checkout page.** Stripe's own fraud tooling (Radar) applies by
  default, but nothing in this codebase adds extra limits (e.g. max
  paid runs per IP per hour). Worth revisiting before real traffic, not
  before that.
- **`PUBLIC_BASE_URL` must be the real HTTPS deployment URL before this
  goes live**, not `localhost` - Stripe redirects the browser there
  after Checkout, and Checkout Session ids should not be exchanged over
  an unencrypted connection.
- **Operations hub limits.**
  - Single process only. The one-executor-per-run guarantee and the file
    stores assume one server process. Do not run multiple workers or replicas
    without moving the stores to a database.
  - Webhook connector secrets are stored in plain text in `HUB_DATA_DIR`
    (`connectors.json`, owner-only permissions). Treat that volume as secret
    and keep it out of git (`hub_data/` is already ignored).
  - Uploaded media and outputs under `HUB_DATA_DIR/files` are not deleted
    automatically. Clear them on your own schedule.
  - Set `LONGFORM_MAX_SEGMENT_SECONDS` to your actual lipsync plan limit. The
    default is a conservative placeholder.
  - Each long-form segment is a paid lipsync generation. If a later segment
    fails, the earlier ones were still spent.
  - The brief agent and the alignment check use external model and
    transcription APIs. They are covered by automated tests with fake
    clients; a live run needs `ANTHROPIC_API_KEY` and `GROQ_API_KEY`.
  - Forecasting claims come from backtests on labelled data. Demand history
    shorter than about two years gets no yearly seasonality. Intermittent
    series get no claim. Safety stock uses the raw backtest error spread, not
    the widened prediction intervals.
  - Cost covers priced, measured lines only, and time saved is an operator
    assumption (see the ROI section).

## Project layout

```
agents/
  orchestrator.py        # LangGraph pipeline: state graph + node functions
  longform.py            # long-form graph: split, process, stitch, check
  tools/
    elevenlabs_voice_changer.py   # speech-to-speech voice conversion client
    sync_labs_lipsync.py          # lipsync API client
    video_normalize.py            # rotation-baking video normalization
    qa_checks.py                  # automated duration + face-presence QA
    consistency_checks.py         # cross-segment resolution/fps/loudness checks
    brief_alignment.py            # transcript vs brief: WER, phrases
api/
  routes.py               # POST /jobs, GET /jobs/{id}, GET /jobs/{id}/output, GET /health
  hub.py                   # /hub routes: runs, approvals, connectors, ROI
  demo.py                  # POST /demo/jobs (invite-code gated), admin code endpoints
  scheduler.py             # watched-folder auto-submit trigger
  schemas.py                # request/response models
core/
  config.py                 # centralized settings (.env-backed)
  logging.py                 # structured logging setup
  job_store.py                 # in-memory job status/result store
  job_runner.py                 # shared upload-handling + pipeline execution
  access_store.py                # in-memory invite-code store (demo frontend)
  payment_store.py                # single-use redemption tracking for paid sessions
  payments.py                      # Stripe REST API client (Checkout, webhook verify)
hub/
  brief_agent.py             # research -> structured creative brief (LangGraph)
  supervisor.py              # supervisor graph, run store, approval gates
  approvals.py, metrics.py   # review queue, ROI from recorded runs
  connectors.py              # signed, retried webhook delivery
  forecast_job.py            # one forecasting job (pure function)
  forecasting/               # models, backtest, intervals, inventory, finance
  llm.py, research.py        # Claude client with usage metering, safe URL fetch
frontend/
  index.html                 # single-page public demo UI, served at "/"
  console.html, .js, .css    # operations console, served at /console.html
deploy/Dockerfile            # container image (see docker-compose.yml)
main.py                        # FastAPI app entrypoint
tests/
  test_orchestrator_mocked.py     # pipeline tests (real ffmpeg/ffprobe,
                                    # mocked external voice/lipsync APIs)
  test_api_hardening.py            # API auth, upload cap, cleanup-on-reject,
                                    # job-store tests
  test_access_store.py              # invite-code generate/validate/redeem tests
  test_demo_api.py                   # demo submit + admin code endpoint tests
  test_payments.py                    # payment-store redemption + webhook sig tests
  test_demo_payment_api.py             # checkout + payment-gated submit endpoint tests
  test_longform.py, test_consistency_checks.py, test_brief_alignment.py
  test_hub_*.py                        # brief agent, forecasting, supervisor,
                                         # approvals, connectors, ROI, hub API
  ui_smoke/                            # optional console smoke test (Node)
```

## Testing

```bash
python -m pytest tests/ -q
```

The full suite takes a few minutes because it runs real ffmpeg work. To run
only the fast hub tests: `python -m pytest tests/test_hub_*.py -q`.
`tests/ui_smoke/` holds an optional browser-level check of the console (see
its README).

The orchestrator tests exercise the real video-normalization and QA logic
against real files; only the external voice-clone and lipsync API calls
are mocked, so a passing test suite confirms the pipeline's own logic
without spending API quota on every run.
