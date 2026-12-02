'use strict';
/* Operations Console. Vanilla JS, no build step.
   All server data is written with textContent (never innerHTML), so a hostile
   brief, CSV value or webhook name cannot inject markup. */

const S = { key: sessionStorage.getItem('hubKey') || '', tab: 'briefs', timer: null, open: new Set(), seq: 0, pollWanted: false, flash: null };
const TABS = ['briefs', 'video', 'forecast', 'approvals', 'roi', 'setup'];

// ---------------------------------------------------------------- helpers
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (k === 'text') el.textContent = v;
    else el.setAttribute(k, v === true ? '' : v);
  }
  for (const kid of kids.flat()) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
const pct = (x, d = 1) => (x === null || x === undefined ? null : (x * 100).toFixed(d) + '%');
const num = (x, d = 2) => (x === null || x === undefined ? null : Number(x).toLocaleString(undefined, { maximumFractionDigits: d }));
const money = (x) => (x === null || x === undefined ? null : Number(x).toLocaleString(undefined, { maximumFractionDigits: 0 }));
const dur = (s) => (s === null || s === undefined ? null : s < 90 ? s.toFixed(1) + ' s' : (s / 60).toFixed(1) + ' min');
const na = (v, why) => (v === null || v === undefined ? h('span', { class: 'na' }, why ? `n/a (${why})` : 'n/a') : v);
const badge = (s) => h('span', { class: 'badge ' + s }, String(s).replace(/_/g, ' '));
const when = (iso) => (iso ? new Date(iso).toLocaleString() : '');
const short = (id) => id.slice(0, 8);
const kv = (rows) => h('dl', { class: 'kv' }, rows.filter(Boolean).flatMap(([k, v]) => [h('dt', {}, k), h('dd', {}, v)]));
const list = (items) => (items && items.length ? h('ul', { class: 'plain' }, items.map((x) => h('li', {}, typeof x === 'string' ? x : JSON.stringify(x)))) : null);
const field = (label, input, hint) => h('div', { class: 'field' }, h('label', {}, label), input, hint ? h('div', { class: 'hint' }, hint) : null);
const lines = (s) => s.split('\n').map((x) => x.trim()).filter(Boolean);

function notice(msg, info) { S.flash = { msg, info }; }   // shown after the next render, which would otherwise clear it
function banner(msg, info) {
  const b = document.getElementById('banner');
  b.hidden = !msg; b.textContent = msg || ''; b.className = 'banner' + (info ? ' info' : '');
}

async function api(path, opts = {}) {
  const headers = { ...(opts.headers || {}) };
  if (S.key) headers['X-API-Key'] = S.key;
  if (opts.json !== undefined) { headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(opts.json); }
  const res = await fetch(path, { method: opts.method || 'GET', headers, body: opts.body });
  if (res.status === 204) return null;
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    let msg = data.detail || `Request failed (${res.status})`;
    if (Array.isArray(msg)) msg = msg.map((e) => `${(e.loc || []).slice(1).join('.')}: ${e.msg}`).join('; ');
    const err = new Error(msg); err.status = res.status; throw err;
  }
  return data;
}

async function guard(fn) {
  try { banner(''); return await fn(); }
  catch (e) {
    if (e.status === 401) banner(S.key ? 'The server rejected that API key. Check it and press Connect.' : 'Enter the API key (top right) and press Connect.');
    else banner(e.message);
    return null;
  }
}

async function loadVideo(url, host, btn) {
  btn.disabled = true; btn.textContent = 'Loading video...';
  try {
    const res = await fetch(url, { headers: S.key ? { 'X-API-Key': S.key } : {} });
    if (!res.ok) { const d = await res.json().catch(() => ({})); throw new Error(d.detail || `Could not load (${res.status})`); }
    const blob = await res.blob();
    host.replaceChildren(h('video', { controls: true, src: URL.createObjectURL(blob) }));
  } catch (e) { btn.disabled = false; btn.textContent = 'Load video for review'; host.append(h('div', { class: 'err' }, e.message)); }
}

// ------------------------------------------------------------- navigation
function setTab(t) {
  S.tab = t;
  document.querySelectorAll('.tab').forEach((b) => b.classList.toggle('active', b.dataset.tab === t));
  render();
}
async function render() {
  clearTimeout(S.timer);
  const mine = ++S.seq;                       // a newer render makes this one stale
  S.pollWanted = false;
  const real = document.getElementById('view');
  // Draw functions write through this wrapper, so a slow render for a tab the
  // user has already left cannot overwrite the tab they are on.
  const view = { replaceChildren: (...n) => { if (mine === S.seq) real.replaceChildren(...n); }, poll: (on) => { if (mine === S.seq) S.pollWanted = on; } };
  const draw = { briefs: tabBriefs, video: tabVideo, forecast: tabForecast, approvals: tabApprovals, roi: tabRoi, setup: tabSetup }[S.tab];
  await guard(async () => { await draw(view); if (mine === S.seq) await refreshBadge(); });
  if (mine !== S.seq) return;
  if (S.flash) { banner(S.flash.msg, S.flash.info); S.flash = null; }
  if (S.pollWanted) S.timer = setTimeout(render, 3000);
}
async function refreshBadge() {
  const d = await api('/hub/approvals?status=pending').catch(() => null);
  const b = document.getElementById('pendingBadge');
  if (d) { b.textContent = d.items.length; b.hidden = d.items.length === 0; }
}

// -------------------------------------------------------------- run lists
const WORK = { briefs: 'brief', video: 'video', forecast: 'forecast' };

async function runsPanel(work, title, view) {
  const data = await api('/hub/runs?limit=60');
  const mine = data.runs.filter((r) => work in r.steps);
  view.poll(mine.some((r) => ['queued', 'running'].includes(r.status)));
  const panel = h('div', { class: 'panel' }, h('h2', {}, title));
  if (!mine.length) panel.append(h('div', { class: 'na' }, 'No runs yet. Start one above.'));
  for (const r of mine) panel.append(runCard(r, work));
  return panel;
}

const RAIL = { brief: 'Brief agent', brief_review: 'Your approval', video: 'Video agent', video_review: 'Your approval', forecast: 'Forecast agent', forecast_review: 'Your approval' };
// One station per step. Agents are circles, human approvals are squares, so you can see who has the work.
function rail(steps) {
  return h('div', { class: 'rail' }, Object.entries(steps).map(([k, v]) => h('div', { class: `station ${k.endsWith('_review') ? 'gate' : 'agent'} s-${v}` },
    h('span', { class: 'node', 'aria-hidden': 'true' }), h('span', { class: 'st-label' }, RAIL[k] || k), h('span', { class: 'st-state' }, String(v).replace(/_/g, ' ')))));
}

function runCard(r, work) {
  const detail = h('div', { class: 'detail', hidden: !S.open.has(r.run_id) });
  const toggle = h('button', { class: 'small ghost', onclick: async () => {
    if (!detail.hidden) { detail.hidden = true; S.open.delete(r.run_id); return; }
    S.open.add(r.run_id); detail.hidden = false; await fillDetail(detail, r.run_id, work);
  } }, 'Details');
  if (S.open.has(r.run_id)) fillDetail(detail, r.run_id, work);
  const failed = Object.entries(r.steps).filter(([k, v]) => v === 'failed' && !k.endsWith('_review')).map(([k]) => k);
  const retry = failed.map((step) => h('button', { class: 'small warn', onclick: () => guard(async () => {
    await api(`/hub/runs/${r.run_id}/retry`, { method: 'POST', json: { step } }); render();
  }) }, `Retry ${step}`));
  return h('div', { class: 'run' },
    h('div', { class: 'row' }, h('strong', {}, 'Run ' + short(r.run_id)), badge(r.status), r.synthetic ? h('span', { class: 'badge synthetic' }, 'synthetic data') : null,
      r.origin && r.origin !== 'console' ? h('span', { class: 'badge' }, String(r.origin).replace('inbound:', 'from ')) : null,
      h('span', { class: 'meta' }, when(r.created_at)), h('span', { style: 'flex:1' }), retry, toggle),
    rail(r.steps),
    r.status === 'awaiting_approval' ? h('div', { class: 'meta', style: 'margin-top:6px' }, 'Waiting for a decision in the Approvals tab.') : null,
    r.error ? h('div', { class: 'err' }, r.error) : null, detail);
}

const AGENTS = { brief: 'Research and brief agent', brief_review: 'Human approval', video: 'Video production agent', video_review: 'Human approval', forecast: 'Forecasting agent', forecast_review: 'Human approval' };
function traceTable(run) {
  const rows = Object.entries(run.steps).map(([k, v]) => h('tr', {}, h('td', {}, AGENTS[k] || k), h('td', {}, k.replace('_', ' ')), h('td', {}, badge(v.status)), h('td', {}, na(dur(v.duration_s))), h('td', {}, v.error || '')));
  return h('table', {}, h('thead', {}, h('tr', {}, ['Agent', 'Step', 'Status', 'Time', 'Error'].map((x) => h('th', {}, x)))), h('tbody', {}, rows));
}

async function fillDetail(el, runId, work) {
  el.replaceChildren(h('span', { class: 'na' }, 'Loading...'));
  try {
    const run = await api(`/hub/runs/${runId}`);
    const step = run.steps[work] || {};
    const parts = [kv([['Step duration', na(dur(step.duration_s))], ['Step error', step.error]])];
    if (step.result) parts.push({ brief: briefDetail, video: (r) => videoDetail(runId, r), forecast: forecastDetail }[work](step.result));
    parts.push(h('h3', {}, 'Agent trace'), traceTable(run));
    parts.push(h('h3', {}, 'Log'), list(run.log.slice(-8).map((l) => `${when(l.at)}  ${l.message}`)));
    el.replaceChildren(...parts.filter(Boolean));
  } catch (e) { el.replaceChildren(h('div', { class: 'err' }, e.message)); }
}

// ----------------------------------------------------------------- briefs
function briefDetail(res) {
  const b = res.brief;
  const out = [kv([['Model attempts', res.attempts], ['Evidence items', (res.evidence || []).length], ['Lessons applied', (res.lessons_used || []).length || '0']])];
  const rs = res.research || {};
  if ((rs.queries || []).length) out.push(h('h3', {}, 'Web research'), kv([['Searches run', rs.searches === null || rs.searches === undefined ? na(null, 'not reported') : rs.searches], ['Findings kept (each backed by a cited page)', rs.findings_kept]]), h('div', { class: 'hint' }, 'Queries the agent chose:'), list(rs.queries));
  if (res.issues && res.issues.length) out.push(h('div', { class: 'note' }, h('strong', {}, 'Issues the agent could not resolve'), list(res.issues)));
  if (res.problems && res.problems.length) out.push(h('div', { class: 'note' }, h('strong', {}, 'Problems reading sources'), list(res.problems)));
  if (b) {
    out.push(h('h3', {}, 'Evidence'), list((res.evidence || []).map((e) => `${e.source || e.url || 'source'}: ${String(e.text || e.excerpt || '').slice(0, 160)}`)));
    out.push(kv([['Title', b.title], ['Objective', b.objective], ['Audience', b.audience], ['Key message', b.key_message], ['Tone', b.tone], ['Call to action', b.cta],
      ['Must say', (b.required_phrases || []).join(', ') || null], ['Must not say', (b.banned_phrases || []).join(', ') || null], ['Sources', (b.sources || []).join(', ') || null]]));
    out.push(h('h3', {}, `Script (${b.script.split(/\s+/).filter(Boolean).length} words)`), h('pre', { class: 'script' }, b.script));
  }
  return h('div', {}, out);
}

async function tabBriefs(view) {
  const f = {
    goal: h('textarea', { required: true, placeholder: 'What should the video achieve?' }),
    product: h('input', { type: 'text' }), audience: h('input', { type: 'text' }), tone: h('input', { type: 'text' }),
    secs: h('input', { type: 'number', min: 10, max: 600, value: 60 }),
    notes: h('textarea', { placeholder: 'Paste market research, competitor notes, customer quotes' }),
    urls: h('textarea', { placeholder: 'One public https URL per line' }),
    req: h('textarea', { placeholder: 'One phrase per line' }), ban: h('textarea', { placeholder: 'One phrase per line' }),
    web: h('input', { type: 'checkbox' }), searches: h('input', { type: 'number', min: 1, max: 8, value: 5 }),
  };
  const submit = h('button', { type: 'submit' }, 'Draft brief');
  const form = h('form', { onsubmit: (e) => { e.preventDefault(); guard(async () => {
    submit.disabled = true;
    try {
      await api('/hub/runs/brief', { method: 'POST', json: {
        goal: f.goal.value.trim(), product: f.product.value.trim(), audience: f.audience.value.trim(), tone: f.tone.value.trim(),
        target_seconds: Number(f.secs.value), research_notes: f.notes.value, urls: lines(f.urls.value),
        required_phrases: lines(f.req.value), banned_phrases: lines(f.ban.value),
        web_research: f.web.checked, max_web_searches: Number(f.searches.value) || 5 } });
      notice('Brief run started. It will stop for your approval.', true); render();
    } finally { submit.disabled = false; }
  }); } },
    h('div', { class: 'grid wide' },
      field('Goal', f.goal), field('Research notes', f.notes, 'The agent cites these as evidence. Nothing is invented without a source.'),
      h('div', {}, field('Product', f.product), field('Audience', f.audience), field('Tone', f.tone), field('Target length (seconds)', f.secs)),
      h('div', {}, field('Source URLs', f.urls, 'Fetched server-side; private addresses are refused.'), field('Required phrases', f.req), field('Banned phrases', f.ban))),
    h('label', { class: 'row' }, f.web, h('span', {}, 'Let the agent research the market on the web first (each search is billed by Anthropic)')),
    h('div', { class: 'grid', style: 'margin-top:8px' }, field('Maximum web searches', f.searches, 'Only claims a cited page supports are kept as evidence.')),
    submit);
  view.replaceChildren(h('div', { class: 'panel' }, h('h2', {}, 'New creative brief'), form), await runsPanel('brief', 'Brief runs', view));
}

// ------------------------------------------------------------------ video
function videoDetail(runId, res) {
  const out = [kv([['Pipeline status', badge(res.status)], ['Voice', res.voice_source === 'script_read' ? 'Script read aloud (synthetic)' : res.voice_source === 'recorded_read' ? 'Recorded read' : null], ['Brief used', res.brief_used ? 'yes' : 'no'], ['Failure stage', res.error_stage], ['Error', res.error]])];
  const a = res.alignment;
  out.push(h('h3', {}, 'Brief alignment check'));
  out.push(a ? kv([['Result', badge(a.status || 'skipped')], ['Word error rate', na(pct(a.wer))], ['Coverage', na(pct(a.coverage))],
    ['Missing required phrases', (a.missing_required || []).join(', ') || 'none'], ['Banned phrases heard', (a.banned_found || []).join(', ') || 'none']])
    : h('div', { class: 'note' }, 'Not run (no brief, or transcription is not configured). This is a skipped check, not a pass.'));
  const c = res.consistency;
  out.push(h('h3', {}, 'Consistency check'), c ? kv([['Result', badge(c.ok ? 'passed' : 'failed')]]) : h('div', { class: 'na' }, 'Not run'), list(c && c.issues));
  if ((res.checks_skipped || []).length) out.push(h('div', { class: 'note' }, h('strong', {}, 'Checks skipped'), list(res.checks_skipped)));
  if ((res.plan_notes || []).length) out.push(h('h3', {}, 'Plan notes'), list(res.plan_notes));
  out.push(h('h3', {}, `Segments (${(res.segments || []).length})`), h('table', {},
    h('thead', {}, h('tr', {}, ['#', 'Start', 'End', 'Status', 'Error'].map((x) => h('th', {}, x)))),
    h('tbody', {}, (res.segments || []).map((s) => h('tr', {}, h('td', {}, s.index), h('td', {}, num(s.start_s, 1)), h('td', {}, num(s.end_s, 1)), h('td', {}, badge(s.status)), h('td', {}, s.error || ''))))));
  if (res.has_output) {
    const host = h('div'); const btn = h('button', { class: 'small', onclick: () => loadVideo(`/hub/runs/${runId}/output`, host, btn) }, 'Load video for review');
    out.push(h('div', { style: 'margin-top:10px' }, btn, host));
  }
  return h('div', {}, out);
}

async function tabVideo(view) {
  const runs = (await api('/hub/runs?limit=60')).runs.filter((r) => 'brief' in r.steps && r.steps.brief_review === 'done');
  const f = {
    audio: h('input', { type: 'file', accept: '.mp3,.wav,.m4a', required: true }), video: h('input', { type: 'file', accept: '.mp4,.mov', required: true }),
    mode: h('select', {}, h('option', { value: 'none' }, 'No brief (skips the alignment check)'),
      h('option', { value: 'run' }, 'Use an approved brief from an earlier run'), h('option', { value: 'new' }, 'Draft a new brief first, then wait for approval')),
    from: h('select', {}, runs.map((r) => h('option', { value: r.run_id }, 'Run ' + short(r.run_id) + '  ' + when(r.created_at)))),
    goal: h('textarea', { placeholder: 'Goal for the new brief' }), notes: h('textarea', { placeholder: 'Research notes for the new brief' }),
    cap: h('input', { type: 'number', min: 2, max: 600, step: 1, placeholder: 'server default' }),
    voice: h('select', {}, h('option', { value: 'recorded' }, 'My recorded read (uploaded)'), h('option', { value: 'script' }, 'Read the approved brief script aloud (synthetic voice)')),
  };
  const fromField = field('Approved brief', f.from, runs.length ? null : 'No approved briefs yet.');
  const newBox = h('div', {}, field('Brief goal', f.goal), field('Research notes', f.notes));
  const audioField = field('Recorded read (mp3, wav, m4a)', f.audio);
  const sync = () => {
    fromField.hidden = f.mode.value !== 'run'; newBox.hidden = f.mode.value !== 'new';
    const needsBrief = f.mode.value === 'none';
    if (needsBrief && f.voice.value === 'script') f.voice.value = 'recorded';
    for (const o of f.voice.options) o.disabled = o.value === 'script' && needsBrief;
    const script = f.voice.value === 'script';
    audioField.hidden = script; f.audio.required = !script;
  };
  f.mode.addEventListener('change', sync); f.voice.addEventListener('change', sync); sync();
  const submit = h('button', { type: 'submit' }, 'Start long-form run');
  const form = h('form', { onsubmit: (e) => { e.preventDefault(); guard(async () => {
    const fd = new FormData();
    if (f.voice.value === 'script') fd.append('script_voice', 'true'); else fd.append('source_audio', f.audio.files[0]);
    fd.append('reference_video', f.video.files[0]);
    if (f.cap.value) fd.append('max_segment_seconds', f.cap.value);
    if (f.mode.value === 'run') fd.append('brief_run_id', f.from.value);
    if (f.mode.value === 'new') fd.append('brief_request', JSON.stringify({ goal: f.goal.value.trim(), research_notes: f.notes.value }));
    submit.disabled = true;
    try { await api('/hub/runs/video', { method: 'POST', body: fd }); notice('Long-form run started. It stops for approval before it counts.', true); render(); }
    finally { submit.disabled = false; }
  }); } },
    h('div', { class: 'grid' }, field('Voice', f.voice, 'A script read aloud is a synthetic voice, not a recording of a person.'), audioField, field('Reference video (mp4, mov)', f.video),
      field('Segment cap (seconds)', f.cap, 'Set to your Sync Labs plan limit. Longer reads are split at pauses.'), field('Brief', f.mode)),
    fromField, newBox, h('div', { class: 'note' }, 'Each segment is one paid lipsync generation. A run is never repeated automatically. Nothing is read aloud or sent to lipsync until the brief is approved.'), submit);
  view.replaceChildren(h('div', { class: 'panel' }, h('h2', {}, 'New long-form video'), form), await runsPanel('video', 'Video runs', view));
}

// --------------------------------------------------------------- forecast
function claimRow(s) {
  const i = s.interval;
  return h('tr', {}, h('td', {}, s.sku), h('td', {}, s.selected_model), h('td', {}, s.beats_naive_baseline ? badge('passed') : badge('pending')),
    h('td', { class: 'num' }, na(num(s.improvement_vs_naive_pct, 1))), h('td', { class: 'num' }, na(pct(i.holdout_coverage, 0))),
    h('td', { class: 'num' }, i.widening_factor > 1 ? `${num(i.widening_factor)}x` : '1.00x'), h('td', {}, s.claim));
}
function forecastDetail(res) {
  const out = [];
  if (res.synthetic) out.push(h('div', { class: 'note' }, 'SYNTHETIC data. These figures show the method works. They are not a result for any real business.'));
  out.push(kv([['Data source', res.data_source], ['As of', res.as_of], ['Horizon (periods)', res.horizon]]));
  const bad = Object.entries(res.input_issues || {}).flatMap(([k, v]) => v.map((i) => `${k}: ${i.message || JSON.stringify(i)}`));
  if (bad.length) out.push(h('div', { class: 'note' }, h('strong', {}, 'Input issues'), list(bad)));
  const d = res.demand;
  if (d) {
    const p = d.portfolio;
    out.push(h('h3', {}, 'Demand forecast'), kv([['SKUs validated', `${p.n_validated} of ${p.n_skus}`], ['Beat the naive baseline', p.n_beating_naive],
      ['Pooled WAPE (model / naive)', `${num(p.pooled_wape_selected, 3)} / ${num(p.pooled_wape_naive, 3)}`], ['Pooled improvement', na(num(p.pooled_improvement_pct, 1) && num(p.pooled_improvement_pct, 1) + '%')]]));
    out.push(h('table', {}, h('thead', {}, h('tr', {}, ['SKU', 'Model', 'Beats naive', 'Improvement %', 'Held-out coverage', 'Widened', 'Claim'].map((x, n) => h('th', { class: n > 2 && n < 6 ? 'num' : '' }, x)))),
      h('tbody', {}, d.skus.map(claimRow))));
    out.push(h('div', { class: 'hint' }, 'Coverage is measured on held-out origins before any widening. A widened factor was tuned on those same origins, so it is not an independent check.'));
    const warn = d.skus.flatMap((s) => (s.warnings || []).map((w) => `${s.sku}: ${w}`));
    if (warn.length) out.push(h('h3', {}, 'Warnings'), list(warn));
  }
  const inv = res.inventory;
  if (inv && inv.plans.length) out.push(h('h3', {}, 'Inventory plan'), h('table', {},
    h('thead', {}, h('tr', {}, ['SKU', 'Reorder point', 'Safety stock', 'Position', 'Order now', 'Suggested qty'].map((x, n) => h('th', { class: n && n < 4 || n === 5 ? 'num' : '' }, x)))),
    h('tbody', {}, inv.plans.map((p) => h('tr', {}, h('td', {}, p.sku), h('td', { class: 'num' }, num(p.reorder_point, 0)), h('td', { class: 'num' }, num(p.safety_stock, 0)),
      h('td', { class: 'num' }, num(p.inventory_position, 0)), h('td', {}, p.order_now ? 'yes' : 'no'), h('td', { class: 'num' }, num(p.suggested_order_qty, 0)))))));
  if (inv && inv.errors && inv.errors.length) out.push(list(inv.errors.map((e) => `${e.sku}: ${e.error}`)));
  const f = res.finance;
  if (f) {
    const a = f.aging, le = f.late_risk_evaluation;
    out.push(h('h3', {}, 'Receivables'), kv([['Outstanding', money(a.total_outstanding)], ['Overdue', `${money(a.total_overdue)} (${pct(a.overdue_share)})`], ['DSO (90 days)', na(num(f.dso_90d, 1))]]));
    out.push(h('table', {}, h('thead', {}, h('tr', {}, ['Bucket', 'Invoices', 'Amount'].map((x, n) => h('th', { class: n ? 'num' : '' }, x)))),
      h('tbody', {}, Object.entries(a.buckets).map(([k, v]) => h('tr', {}, h('td', {}, k), h('td', { class: 'num' }, v.count), h('td', { class: 'num' }, money(v.amount)))))));
    out.push(h('h3', {}, 'Late-payment risk model'), le.evaluated
      ? kv([['Evaluated on', `${le.n_test} invoices after ${le.split_date}`], ['Brier (model / base rate)', `${num(le.brier_model, 3)} / ${num(le.brier_base_rate, 3)}`], ['AUC', num(le.auc, 2)], ['Beats base rate', le.beats_base_rate ? 'yes' : 'no']])
      : h('div', { class: 'note' }, 'Not evaluated: ' + ((le.warnings || []).join(' ') || 'not enough history.')));
    const proj = (p, label) => [h('h3', {}, label), kv([['Lowest closing balance', money(p.summary.lowest_closing_balance)], ['First week below zero', na(p.summary.first_week_below_zero, 'none')], ['Collections in horizon', money(p.summary.collections_in_horizon)]]),
      h('table', {}, h('thead', {}, h('tr', {}, ['Week', 'Collections', 'Payables', 'Closing'].map((x, n) => h('th', { class: n ? 'num' : '' }, x)))),
        h('tbody', {}, p.weeks.map((w) => h('tr', {}, h('td', {}, `${w.week} (${w.start})`), h('td', { class: 'num' }, money(w.expected_collections)), h('td', { class: 'num' }, money(w.scheduled_payables)), h('td', { class: 'num' }, money(w.closing_balance))))))];
    out.push(...proj(f.cash_projection, 'Cash projection (expected value)'), ...proj(f.cash_projection_stress, `Stress: collections slip ${f.cash_projection_stress.collection_slip_days} days`));
  }
  const cav = [...((d && d.caveats) || []), ...((f && f.caveats) || [])];
  if (cav.length) out.push(h('h3', {}, 'Caveats'), list(cav));
  return h('div', {}, out);
}

async function tabForecast(view) {
  const f = {
    sample: h('input', { type: 'checkbox' }), demand: h('input', { type: 'file', accept: '.csv' }), inv: h('input', { type: 'file', accept: '.csv' }), pay: h('input', { type: 'file', accept: '.csv' }),
    horizon: h('input', { type: 'number', min: 1, max: 26, value: 8 }), weeks: h('input', { type: 'number', min: 1, max: 26, value: 8 }),
    bal: h('input', { type: 'number', step: 'any', placeholder: 'opening cash' }), asof: h('input', { type: 'text', placeholder: 'YYYY-MM-DD (default today)' }),
    stock: h('textarea', { placeholder: 'Optional inventory plan, JSON. Example:\n{"lead_time_periods":2,"service_level":0.95,"order_cost":50,"holding_cost_per_unit_year":4,"stock":{"SKU-1":{"on_hand":100,"on_order":0}}}' }),
  };
  const submit = h('button', { type: 'submit' }, 'Run forecast');
  const form = h('form', { onsubmit: (e) => { e.preventDefault(); guard(async () => {
    const fd = new FormData();
    fd.append('use_sample', f.sample.checked ? 'true' : 'false');
    for (const [k, el] of [['demand_csv', f.demand], ['invoices_csv', f.inv], ['payables_csv', f.pay]]) if (el.files[0]) fd.append(k, el.files[0]);
    fd.append('horizon', f.horizon.value); fd.append('weeks', f.weeks.value);
    if (f.bal.value !== '') fd.append('opening_balance', f.bal.value);
    if (f.asof.value.trim()) fd.append('as_of', f.asof.value.trim());
    if (f.stock.value.trim()) fd.append('inventory_json', f.stock.value.trim());
    submit.disabled = true;
    try { await api('/hub/runs/forecast', { method: 'POST', body: fd }); notice('Forecast run started.', true); render(); } finally { submit.disabled = false; }
  }); } },
    h('label', { class: 'row' }, f.sample, h('span', {}, 'Use the built-in SYNTHETIC sample data (clearly labelled everywhere, excluded from ROI)')),
    h('div', { class: 'grid', style: 'margin-top:12px' }, field('Demand CSV', f.demand, 'sku, period, units'), field('Invoices CSV', f.inv), field('Payables CSV', f.pay, 'Needs an invoices file'),
      field('Forecast horizon (periods)', f.horizon), field('Cash projection (weeks)', f.weeks), field('Opening cash balance', f.bal), field('As-of date', f.asof)),
    field('Inventory plan (optional)', f.stock, 'Plans are made only for SKUs listed under stock.'), submit);
  view.replaceChildren(h('div', { class: 'panel' }, h('h2', {}, 'New forecast'), form), await runsPanel('forecast', 'Forecast runs', view));
}

// -------------------------------------------------------------- approvals
function approvalBody(it) {
  const s = it.summary || {};
  if (it.kind === 'brief') return h('div', {}, kv([['Key message', s.key_message], ['Call to action', s.cta], ['Script length', `${s.script_words} words`], ['Attempts', s.attempts], ['Evidence items', s.evidence_count], ['Sources', (s.sources || []).join(', ') || null]]),
    s.issues && s.issues.length ? h('div', { class: 'note' }, h('strong', {}, 'Unresolved issues'), list(s.issues)) : null, h('pre', { class: 'script' }, s.script_preview || ''));
  if (it.kind === 'video') {
    const host = h('div'); const btn = h('button', { class: 'small', onclick: () => loadVideo(s.output_url, host, btn) }, 'Load video for review');
    return h('div', {}, kv([['Pipeline status', badge(s.pipeline_status || 'unknown')], ['Segments', s.segments], ['Alignment', badge(s.alignment_status || 'skipped')], ['Word error rate', na(pct(s.wer))], ['Coverage', na(pct(s.coverage))],
      ['Consistency', s.consistency_ok === null || s.consistency_ok === undefined ? na(null, 'not run') : badge(s.consistency_ok ? 'passed' : 'failed')]]),
      list(s.consistency_issues), (s.checks_skipped || []).length ? h('div', { class: 'note' }, h('strong', {}, 'Checks skipped (not passed)'), list(s.checks_skipped)) : null, s.reasons ? h('div', { class: 'err' }, s.reasons) : null, btn, host);
  }
  return h('div', {}, it.synthetic ? h('div', { class: 'note' }, 'SYNTHETIC data. Approving this does not validate a real result.') : null,
    kv([['Data source', s.data_source], ['SKUs beating naive', na(s.skus_beating_naive)], ['Late-risk beats base rate', s.late_risk_beats_base_rate === null || s.late_risk_beats_base_rate === undefined ? na(null) : s.late_risk_beats_base_rate ? 'yes' : 'no'],
      ['Lowest projected balance', na(money(s.lowest_projected_balance))], ['First week below zero', na(s.first_week_below_zero, 'none')]]),
    h('h3', {}, 'Claims being approved'), list((s.claims || []).map((c) => `${c.sku}: ${c.claim}`)), (s.caveats || []).length ? h('div', {}, h('h3', {}, 'Caveats'), list(s.caveats)) : null);
}

function decisionForm(it) {
  const who = h('input', { type: 'text', placeholder: 'Your name', value: sessionStorage.getItem('reviewer') || '' });
  const note = h('textarea', { placeholder: 'Comment (required to reject or ask for changes)' });
  const go = (decision) => guard(async () => {
    if (decision !== 'approved' && !note.value.trim()) { banner('A comment is required to reject or ask for changes.'); return; }
    sessionStorage.setItem('reviewer', who.value.trim());
    await api(`/hub/approvals/${it.id}/decision`, { method: 'POST', json: { decision, comment: note.value, reviewer: who.value } });
    notice(`Recorded: ${decision}.`, true); render();
  });
  return h('div', { class: 'detail' }, h('div', { class: 'grid' }, field('Reviewer', who), field('Comment', note)),
    h('div', { class: 'row' }, h('button', { class: 'good', onclick: () => go('approved') }, 'Approve'), h('button', { class: 'warn', onclick: () => go('revise') }, 'Request changes'), h('button', { class: 'bad', onclick: () => go('rejected') }, 'Reject')));
}

async function tabApprovals(view) {
  const all = (await api('/hub/approvals')).items;
  const pending = all.filter((i) => i.status === 'pending'), done = all.filter((i) => i.status !== 'pending');
  const card = (it) => h('div', { class: 'run' }, h('div', { class: 'row' }, h('strong', {}, it.title), badge(it.kind), it.synthetic ? h('span', { class: 'badge synthetic' }, 'synthetic data') : null,
    h('span', { class: 'meta' }, `run ${short(it.run_id)}  ${when(it.created_at)}`)), h('div', { class: 'detail' }, approvalBody(it)), decisionForm(it));
  view.replaceChildren(
    h('div', { class: 'panel' }, h('h2', {}, `Waiting for you (${pending.length})`), pending.length ? pending.map(card) : h('div', { class: 'na' }, 'Nothing is waiting.')),
    h('div', { class: 'panel' }, h('h2', {}, 'Decided'), done.length ? h('table', {}, h('thead', {}, h('tr', {}, ['Item', 'Kind', 'Decision', 'Reviewer', 'Comment', 'When'].map((x) => h('th', {}, x)))),
      h('tbody', {}, done.map((i) => h('tr', {}, h('td', {}, i.title), h('td', {}, i.kind), h('td', {}, badge(i.status)), h('td', {}, i.reviewer || ''), h('td', {}, i.comment || ''), h('td', {}, when(i.decided_at)))))) : h('div', { class: 'na' }, 'No decisions yet.')));
}

// -------------------------------------------------------------------- roi
const WF = { brief: 'Briefs', video: 'Long-form video', forecast: 'Forecasting' };

function qualityRows(wf, q) {
  if (wf === 'brief') return [['First-pass rate', na(pct(q.first_pass_rate, 0), 'no runs')], ['Average attempts', na(num(q.avg_attempts, 1))]];
  if (wf === 'video') return [['Alignment pass rate', na(pct(q.alignment_pass_rate, 0), 'no checked runs')], ['Runs checked / skipped', `${q.alignment_runs_checked} / ${q.alignment_runs_skipped}`], ['Average word error rate', na(pct(q.avg_wer))],
    ['Segments needing review', `${q.segments_needing_review} of ${q.segments_total}`], ['Checks skipped (total)', q.checks_skipped_total]];
  return [['SKUs validated / beating naive', `${q.skus_validated} / ${q.skus_beating_naive}`], ['Average pooled improvement', na(q.avg_pooled_improvement_pct === null ? null : num(q.avg_pooled_improvement_pct, 1) + '%')],
    ['Late-risk model beat base rate', `${q.late_risk_beat_base_rate_runs} of ${q.late_risk_runs_evaluated} runs`]];
}

function roiCard(wf, w, base, onSave) {
  const man = h('input', { type: 'number', min: 0, step: 'any', value: base ? base.manual_minutes : '' });
  const rev = h('input', { type: 'number', min: 0, step: 'any', value: base ? base.review_minutes : '' });
  const ts = w.time_saved, c = w.cost, u = w.usage;
  return h('div', { class: 'panel' }, h('h2', {}, WF[wf]),
    h('div', { class: 'grid' },
      h('div', {}, h('div', { class: 'stat' }, w.runs), h('div', { class: 'statlabel' }, 'runs recorded')),
      h('div', {}, h('div', { class: 'stat' }, na(pct(w.completed_rate, 0))), h('div', { class: 'statlabel' }, 'completed without failure')),
      h('div', {}, h('div', { class: 'stat' }, na(pct(w.reviews.approval_rate, 0))), h('div', { class: 'statlabel' }, `approved by a person (${w.reviews.approved} of ${w.reviews.decided})`)),
      h('div', {}, h('div', { class: 'stat' }, na(dur(w.avg_duration_s))), h('div', { class: 'statlabel' }, 'average run time'))),
    h('h3', {}, 'Quality (measured)'), kv(qualityRows(wf, w.quality)),
    h('h3', {}, 'Usage (measured)'), kv([['Model calls', u.llm_calls], ['Tokens in / out', u.llm_input_tokens === null ? na(null, 'not reported') : `${num(u.llm_input_tokens, 0)} / ${num(u.llm_output_tokens, 0)}`], ['Lipsync generations', u.lipsync_generations],
      ['Average review time', na(dur(w.reviews.avg_review_latency_s))]]),
    h('h3', {}, 'Cost'), c.amount_usd === null ? h('div', { class: 'na' }, 'n/a: ' + (c.reason || 'not configured')) : kv([['Total', '$' + num(c.amount_usd, 2)], ['Per approved output', c.per_approved_output_usd === null ? na(null) : '$' + num(c.per_approved_output_usd, 2)]]),
    (c.excluded || []).length ? h('div', { class: 'hint' }, 'Not included: ' + c.excluded.join('; ')) : null,
    h('h3', {}, 'Time saved'), ts.estimated_minutes === null ? h('div', { class: 'na' }, 'n/a: ' + ts.reason) : kv([['Estimate', `${num(ts.estimated_minutes, 0)} minutes (${num(ts.estimated_minutes / 60, 1)} h)`], ['Basis', 'Your baseline below. An assumption, not a measurement.']]),
    h('div', { class: 'grid', style: 'margin-top:8px' }, field('Minutes to do one by hand', man), field('Minutes to review one output', rev)),
    h('button', { class: 'small ghost', onclick: () => onSave(wf, man.value, rev.value) }, 'Save baseline'));
}

async function tabRoi(view) {
  const inc = S.includeSynthetic || false;
  const [roi, bl] = await Promise.all([api('/hub/roi?include_synthetic=' + inc), api('/hub/roi/baselines')]);
  const toggle = h('input', { type: 'checkbox', checked: inc, onchange: (e) => { S.includeSynthetic = e.target.checked; render(); } });
  const save = (wf, m, r) => guard(async () => {
    if (m === '' || r === '') { banner('Enter both minutes to save a baseline.'); return; }
    await api('/hub/roi/baselines', { method: 'PUT', json: { baselines: { [wf]: { manual_minutes: Number(m), review_minutes: Number(r) } } } }); notice('Baseline saved.', true); render();
  });
  view.replaceChildren(
    h('div', { class: 'panel' }, h('h2', {}, 'Return on investment'), h('label', { class: 'row' }, toggle, h('span', {}, 'Include synthetic-data runs (never quote these as results)')),
      roi.excluded_synthetic_runs ? h('div', { class: 'hint' }, `${roi.excluded_synthetic_runs} synthetic run(s) excluded.`) : null, list(roi.notes)),
    ...Object.keys(WF).map((wf) => roiCard(wf, roi.workflows[wf], bl.baselines[wf], save)));
}

// ------------------------------------------------------------------ setup
async function tabSetup(view) {
  const [st, cn, dl, ins, iev] = await Promise.all([api('/hub/status'), api('/hub/connectors'), api('/hub/deliveries?limit=25'), api('/hub/inbound-sources'), api('/hub/inbound-events?limit=25')]);
  const yes = (b) => badge(b ? 'passed' : 'pending');
  const name = h('input', { type: 'text', placeholder: 'crm-hook' }), url = h('input', { type: 'text', placeholder: 'https://...' });
  const kind = h('select', {}, h('option', { value: 'json' }, 'Generic JSON webhook (n8n, Make, Zapier, your own service)'), h('option', { value: 'slack' }, 'Slack incoming webhook'));
  const ev = h('input', { type: 'text', placeholder: '* for everything, or brief.approved, video.approved, run.failed' }), sec = h('input', { type: 'password', autocomplete: 'off', placeholder: 'Optional signing secret' });
  const add = h('form', { onsubmit: (e) => { e.preventDefault(); guard(async () => {
    await api('/hub/connectors', { method: 'POST', json: { name: name.value.trim(), url: url.value.trim(), kind: kind.value, events: ev.value.trim() ? ev.value.split(',').map((x) => x.trim()).filter(Boolean) : ['*'], secret: sec.value || null } });
    notice('Connector added.', true); render();
  }); } }, h('div', { class: 'grid' }, field('Name', name), field('URL (https, public)', url), field('Type', kind), field('Events', ev, 'Comma separated. Exact names or a single *.'), field('Secret', sec, 'Bodies are signed with HMAC-SHA256 in X-Hub-Signature-256.')),
    h('button', { type: 'submit', class: 'small' }, 'Add connector'));
  const inName = h('input', { type: 'text', placeholder: 'crm-leads' });
  const inGoal = h('input', { type: 'text', placeholder: 'Default goal if the sender gives none' });
  const addIn = h('form', { onsubmit: (e) => { e.preventDefault(); guard(async () => {
    const made = await api('/hub/inbound-sources', { method: 'POST', json: { name: inName.value.trim(), defaults: inGoal.value.trim() ? { goal: inGoal.value.trim() } : {} } });
    S.newSecret = made; notice('Source created. Copy the secret now: it is shown once.', true); render();
  }); } }, h('div', { class: 'grid' }, field('Source name', inName, 'Letters, digits, dash, underscore.'), field('Default goal (optional)', inGoal, 'Used when the sender gives no goal.')), h('button', { type: 'submit', class: 'small' }, 'Create source'));
  const secretBox = S.newSecret ? h('div', { class: 'note' }, h('strong', {}, `Secret for ${S.newSecret.name} (shown once)`), h('pre', { class: 'script' }, `${S.newSecret.secret}\nPOST ${location.origin}${S.newSecret.endpoint}\nHeader: X-Hub-Signature-256: sha256=<HMAC-SHA256 of the raw body with this secret>`)) : null;
  S.newSecret = null;
  view.replaceChildren(
    h('div', { class: 'panel' }, h('h2', {}, 'Setup status'), kv([['Brief model (Claude)', yes(st.configured.brief_model)], ['Transcription (Groq)', yes(st.configured.transcription)], ['Lipsync (Sync Labs)', yes(st.configured.lipsync)], ['Voice conversion and script voice (ElevenLabs)', yes(st.configured.voice_conversion)], ['Web search price set', yes(st.prices_configured.web_search_per_1000_usd)],
      ['Segment cap (seconds)', st.longform_max_segment_seconds], ['Model prices set', yes(st.prices_configured.llm_input_per_mtok_usd && st.prices_configured.llm_output_per_mtok_usd)], ['Lipsync price set', yes(st.prices_configured.lipsync_per_generation_usd)]]),
      h('div', { class: 'hint' }, 'A missing key means that step reports skipped or unavailable. It is never shown as passed.')),
    h('div', { class: 'panel' }, h('h2', {}, 'Webhook connectors'), h('div', { class: 'hint' }, 'Anything that accepts a webhook can receive approved work. Native CRM or accounting integrations are built per client, usually behind an n8n flow listening here.'),
      cn.connectors.length ? h('table', {}, h('thead', {}, h('tr', {}, ['Name', 'Type', 'Events', 'Signed', ''].map((x) => h('th', {}, x)))), h('tbody', {}, cn.connectors.map((c) => h('tr', {}, h('td', {}, c.name), h('td', {}, c.kind), h('td', {}, c.events.join(', ')), h('td', {}, c.has_secret ? 'yes' : 'no'),
        h('td', {}, h('div', { class: 'row' }, h('button', { class: 'small ghost', onclick: () => guard(async () => { const r = await api(`/hub/connectors/${encodeURIComponent(c.name)}/test`, { method: 'POST' }); notice(`Test ${r.status}${r.error ? ': ' + r.error : ''}`, r.status === 'sent'); render(); }) }, 'Send test'),
          h('button', { class: 'small bad', onclick: () => guard(async () => { await api(`/hub/connectors/${encodeURIComponent(c.name)}`, { method: 'DELETE' }); render(); }) }, 'Remove'))))))) : h('div', { class: 'na' }, 'No connectors yet.'),
      h('h3', {}, 'Add a connector'), add),
    h('div', { class: 'panel' }, h('h2', {}, 'Inbound sources'), h('div', { class: 'hint' }, 'A signed webhook from another app starts a brief run here. The result still waits for a person, and approval alerts go to your connectors.'),
      secretBox,
      ins.sources.length ? h('table', {}, h('thead', {}, h('tr', {}, ['Name', 'Endpoint', 'Hourly cap', ''].map((x) => h('th', {}, x)))), h('tbody', {}, ins.sources.map((s) => h('tr', {}, h('td', {}, s.name), h('td', {}, h('code', {}, `/hub/inbound/${s.name}`)), h('td', {}, s.max_per_hour),
        h('td', {}, h('button', { class: 'small bad', onclick: () => guard(async () => { await api(`/hub/inbound-sources/${encodeURIComponent(s.name)}`, { method: 'DELETE' }); render(); }) }, 'Remove')))))) : h('div', { class: 'na' }, 'No inbound sources yet.'),
      h('h3', {}, 'Add an inbound source'), addIn,
      h('h3', {}, 'Recent inbound events'), iev.events && iev.events.length ? h('table', {}, h('thead', {}, h('tr', {}, ['When', 'Source', 'Outcome', 'Reason'].map((x) => h('th', {}, x)))), h('tbody', {}, iev.events.map((v) => h('tr', {}, h('td', {}, when(v.at)), h('td', {}, v.source), h('td', {}, badge(v.outcome)), h('td', {}, v.reason || ''))))) : h('div', { class: 'na' }, 'Nothing received yet.')),
    h('div', { class: 'panel' }, h('h2', {}, 'Recent deliveries'), dl.deliveries.length ? h('table', {}, h('thead', {}, h('tr', {}, ['When', 'Connector', 'Event', 'Result', 'Attempts', 'Detail'].map((x) => h('th', {}, x)))),
      h('tbody', {}, dl.deliveries.map((d) => h('tr', {}, h('td', {}, when(d.at)), h('td', {}, d.connector), h('td', {}, d.event), h('td', {}, badge(d.status)), h('td', {}, d.attempts), h('td', {}, d.error || d.http_status || ''))))) : h('div', { class: 'na' }, 'Nothing sent yet.')));
}

// ------------------------------------------------------------------- init
document.getElementById('tabs').addEventListener('click', (e) => { const t = e.target.closest('.tab'); if (t) setTab(t.dataset.tab); });
document.getElementById('keyForm').addEventListener('submit', (e) => {
  e.preventDefault();
  S.key = document.getElementById('apiKey').value.trim();
  sessionStorage.setItem('hubKey', S.key);   // per tab, cleared when the tab closes
  render();
});
document.getElementById('apiKey').value = S.key;
setTab(TABS.includes(location.hash.slice(1)) ? location.hash.slice(1) : 'briefs');
window.addEventListener('hashchange', () => { const t = location.hash.slice(1); if (TABS.includes(t)) setTab(t); });
