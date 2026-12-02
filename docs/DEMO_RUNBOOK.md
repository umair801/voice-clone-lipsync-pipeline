# Demo runbook: Operations Console

A 6 to 8 minute walkthrough for a recording or a live call. It shows five
workflows end to end and says plainly what is measured, what is assumed and
what is not verified. Use the public name "AI Avatar Video Pipeline" or
"Voice-Clone Content Automation Agent" when speaking.

## Before you record (10 minutes)

1. Server is up and the console loads at `/console.html`. Enter the value of
   `PIPELINE_API_KEY`.
2. Setup tab, "Setup status": every row you plan to show is "passed".
   - Brief model (Claude): required for briefs and web research.
   - Transcription (Groq): required for the brief alignment check. If it is
     "pending", the alignment check will say "skipped". Do not call it a pass.
   - Lipsync and voice conversion: required only for the video segment.
3. Setup tab, "Webhook connectors": add one connector that points at a
   public https endpoint you control (an n8n webhook, or a webhook.site
   address). Subscribe it to `approval.requested` and `brief.approved`.
   Click "Send test" and confirm it shows `sent`.
4. Setup tab, "Inbound sources": create a source named `crm-leads`. Copy the
   secret now, it is shown once. Keep it in a note, not on screen.
5. ROI tab: enter manual and review minutes only if you can defend them. Leave
   them blank otherwise; the view then says "n/a" instead of inventing a figure.
6. Decide the video segment in advance. Each segment is one paid lipsync
   generation. Use a short read (under your plan's segment cap) and pre-render
   it, or show a previous approved run, rather than spending live.

## Click path and talk track

### 1. Creative workflow automation (market research to brief)

- Briefs tab. Goal: one real campaign goal. Tick "research the market on the
  web", set searches to 3 to 5. Draft brief.
- When it reaches "awaiting approval", open Details. Show: the web research
  queries the agent chose, each finding with its page URL and excerpt, the
  script, and the agent trace.
- Say: "Every claim in the brief points at a page. If the agent cannot find a
  supported claim it says so rather than guessing. A person approves it."
- Do not say: "it identifies the trends" as a fact about the market. Say it
  gathers cited evidence for a person to judge.

### 2. AI video production (brief to video, then checked)

- Video tab. Voice: "Read the approved brief script aloud (synthetic
  voice)". Brief: the approved run. Upload reference footage. Start.
- Show the stop at the approval gate, then the result: alignment check
  (word error rate, coverage, missing and banned phrases), consistency check,
  segments.
- Say: "The script is read by a synthetic voice and lipsynced to real footage
  of the speaker. A person watches it before it counts."
- If transcription is not configured: "this check is skipped, and the console
  says skipped, not passed."

### 3. AI agents (task in, research, then production)

- Open the Details of the brief run, then "Agent trace": research and brief
  agent, human approval, video production agent, human approval. One agent
  gathers, one processes, a person approves between them.
- Say: "Routing is a fixed plan, not a model call. Resuming never repeats a
  finished step, so it cannot start a second paid generation."

### 4. Forecasting (inventory, receivables)

- Forecasting tab. Tick the built-in sample, which is SYNTHETIC and labelled
  everywhere. Run. Open Details: per-SKU model, beats naive baseline, held-out
  coverage, inventory plan, cash projection with a stress case.
- Say only what the backtest supports: on the synthetic series the selected
  model cut WAPE by 37.5% against a naive baseline, and series with no
  structure get no claim. Do not present synthetic results as a result for the
  client's business. Offer to run it on their sales history under NDA.
- Not built: intermittent-demand methods (Croston). Say so if asked.

### 5. General business automation (app to app, notify)

- From a terminal, send a signed request to the inbound endpoint (see the
  README for the openssl and curl lines). It returns 202 with a run id.
- Console: the run appears with a "from crm-leads" badge. Your connector
  receives `approval.requested`. Show it arrive in n8n or webhook.site.
- Approve in the console. The connector receives `brief.approved`.
- Say: "Any app that can send a webhook can start this, and any app that can
  receive one gets the result. The signed request is rejected without a valid
  signature. A repeat of the same request returns the same run."
- Show the inbound events table: accepted, rejected and duplicate entries,
  with no payloads stored.

### 6. Close with the honest numbers

- ROI tab: runs, approval rate, measured model usage and web searches, lipsync
  generations, cost only where a price is set, time saved only from the
  baselines entered and labelled an assumption.

## Claims you may make

- Each step stops for a person's approval; nothing is auto-approved.
- Checks that could not run are shown as skipped.
- Web research findings carry a page URL and excerpt.
- Inbound requests are signed, rate limited and de-duplicated.
- Forecast claims are limited to what the held-out backtest shows.

## Claims you may not make

- That the alignment check ran live, unless Setup shows transcription passed.
- That lipsync quality is guaranteed. It depends on the footage and needs
  review.
- That synthetic forecast figures describe a real business.
- That a brief is market research. It is one run's cited evidence.
- That it connects natively to a CRM or accounting package. It connects by
  webhook; native integrations are built per client.

## Deploy checklist (Railway)

Set these variables on the service, then redeploy:

| Variable | Why |
|---|---|
| `PIPELINE_API_KEY` | hub routes are disabled (503) without it |
| `ANTHROPIC_API_KEY` | briefs and web research |
| `GROQ_API_KEY` | transcription for the alignment check |
| `SYNC_LABS_API_KEY`, `ELEVENLABS_API_KEY`, `ELEVENLABS_TARGET_VOICE_ID` | lipsync and voice |
| `SCRIPT_READ_VOICE_ID` | voice for script-to-speech (optional) |
| `LONGFORM_MAX_SEGMENT_SECONDS` | your Sync Labs plan's per-generation limit |
| `HUB_DATA_DIR` | point at a mounted volume or runs are lost on redeploy |
| `LLM_PRICE_*`, `LIPSYNC_PRICE_PER_GENERATION_USD`, `WEB_SEARCH_PRICE_PER_1000_USD` | cost in ROI (leave empty to show "not configured") |
| `HUB_ALLOW_OPEN_ACCESS` | keep `false` |
| `HUB_ALLOW_PRIVATE_WEBHOOKS` | keep `false` |

After deploy: open `/console.html`, check Setup status, send a test connector
delivery, run one brief, and confirm `/health` answers.

## Known gaps to fix before relying on this in front of a client

- Groq transcription was blocked from the development network (HTTP 403), so
  the alignment check has only been exercised with test doubles. Verify it once
  from the deployed server.
- Script-to-speech and the brief-to-video path are covered by tests with fakes
  and have not been run against the paid APIs.
- The Docker image has not been built yet.
