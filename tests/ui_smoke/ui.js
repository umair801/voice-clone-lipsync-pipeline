const { JSDOM } = require('jsdom');
const BASE = 'http://127.0.0.1:8765';
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
let pass = 0, fail = 0;
const ok = (c, m) => { c ? pass++ : fail++; console.log((c ? 'PASS ' : 'FAIL ') + m); };
(async () => {
  const [html, js, css] = await Promise.all(['/console.html', '/console.js', '/console.css'].map(async (p) => { const r = await fetch(BASE + p); ok(r.ok, `served ${p}`); return r.text(); }));
  const errors = [];
  const dom = new JSDOM(html, { url: BASE + '/console.html', runScripts: 'outside-only', pretendToBeVisual: true });
  const w = dom.window, d = w.document;
  const T0 = Date.now(); const flog = []; w.fetch = (u, o) => { flog.push(((Date.now() - T0) / 1000).toFixed(1) + ' ' + String(u).replace(/[0-9a-f-]{36}/, 'ID')); return fetch(new URL(u, BASE), o); }; w.FormData = FormData; w.URL.createObjectURL = () => 'blob:x';
  w.addEventListener('error', (e) => errors.push(String(e.message || e)));
  w.addEventListener('unhandledrejection', (e) => errors.push('unhandled ' + e.reason));
  const view = () => d.getElementById('view'), banner = () => d.getElementById('banner');
  const until = async (fn, ms = 20000, label = '') => { const t = Date.now(); while (Date.now() - t < ms) { try { if (fn()) return true; } catch (e) {} await sleep(150); } console.log('  timeout waiting: ' + label); return false; };
  const click = (el) => el.dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
  const btn = (txt, root = d) => [...root.querySelectorAll('button')].find((b) => b.textContent.trim() === txt);
  const tab = (t) => click(d.querySelector(`.tab[data-tab="${t}"]`));
  const set = (el, v) => { el.value = v; el.dispatchEvent(new w.Event('input', { bubbles: true })); };
  const submit = (form) => form.dispatchEvent(new w.Event('submit', { bubbles: true, cancelable: true }));

  w.eval(js);
  // 1. no key -> clear message, no crash
  ok(await until(() => banner().textContent.includes('API key'), 5000, 'key banner'), 'no key: banner asks for the API key');
  // 2. connect
  set(d.getElementById('apiKey'), 'wrong'); submit(d.getElementById('keyForm'));
  ok(await until(() => banner().textContent.includes('rejected that API key'), 5000, 'wrong key'), 'wrong key: says the key was rejected');
  set(d.getElementById('apiKey'), 'ui-key'); submit(d.getElementById('keyForm'));
  ok(await until(() => view().textContent.includes('New creative brief'), 8000, 'brief tab'), 'right key: Briefs tab renders');
  ok(banner().hidden, 'banner cleared after connecting');

  // 3. brief run with a hostile goal string
  const evil = '<img src=x onerror="window.__pwn=1">Launch the spring campaign';
  const ta = view().querySelectorAll('textarea'); set(ta[0], evil);
  submit(view().querySelector('form'));
  ok(await until(() => banner().textContent.includes('Brief run started'), 8000, 'notice'), 'success notice survives the re-render');
  ok(await until(() => view().textContent.includes('awaiting approval'), 15000, 'brief awaiting'), 'brief run reaches the approval gate');
  ok(view().querySelector('img') === null && !w.__pwn, 'hostile input is not rendered as markup');

  // 4. approvals: brief
  tab('approvals');
  ok(await until(() => view().textContent.includes('Spring launch'), 8000, 'approval card'), 'Approvals tab shows the brief awaiting decision');
  ok(d.getElementById('pendingBadge').textContent === '1' && !d.getElementById('pendingBadge').hidden, 'pending badge shows 1');
  const rejectBtn = btn('Reject', view()); click(rejectBtn);
  ok(await until(() => banner().textContent.includes('comment is required'), 3000, 'comment banner'), 'reject without comment is blocked in the UI');
  set(view().querySelector('input[placeholder="Your name"]'), 'Umair');
  click(btn('Approve', view()));
  ok(await until(() => view().textContent.includes('Decided') && view().querySelector('table'), 8000, 'decided'), 'approve recorded and listed under Decided');
  ok(await until(() => d.getElementById('pendingBadge').hidden, 5000, 'badge hidden'), 'pending badge clears');

  // 5. forecast (synthetic sample)
  tab('forecast');
  ok(await until(() => view().textContent.includes('New forecast'), 5000, 'forecast tab'), 'Forecasting tab renders');
  view().querySelector('input[type=checkbox]').checked = true;
  submit(view().querySelector('form'));
  ok(await until(() => [...view().querySelectorAll('.run')].some((r) => r.textContent.includes('awaiting approval')), 40000, 'forecast awaiting'), 'forecast run reaches the approval gate');
  ok(view().textContent.includes('synthetic data'), 'run is labelled synthetic');
  click(btn('Details', view()));
  ok(await until(() => view().textContent.includes('SKU-SEASONAL') && view().textContent.includes('Held-out coverage'), 8000, 'detail'), 'forecast detail shows per-SKU claims and held-out coverage');
  ok(view().textContent.includes('Cash projection') && view().textContent.includes('Stress: collections slip 14 days'), 'cash projection and stress scenario shown');
  ok(view().textContent.includes('SYNTHETIC data'), 'detail carries the synthetic warning');

  // 6. reject forecast with a comment
  tab('approvals');
  ok(await until(() => view().textContent.includes('Claims being approved'), 8000, 'forecast approval'), 'forecast approval lists the claims');
  set(view().querySelector('textarea'), 'synthetic only, do not rely on it'); click(btn('Reject', view()));
  ok(await until(() => [...view().querySelectorAll('table td')].some((t) => t.textContent === 'rejected'), 8000, 'rejected row'), 'reject with comment recorded');

  // 7. ROI
  tab('roi');
  ok(await until(() => view().textContent.includes('Return on investment') && view().textContent.includes('Time saved'), 8000, 'roi'), 'ROI tab renders');
  ok(view().textContent.includes('synthetic run(s) excluded'), 'synthetic runs are excluded by default');
  ok(view().textContent.includes('n/a: no baseline entered'), 'time saved shows n/a without a baseline');
  ok(view().textContent.includes('n/a: no model calls recorded') && view().textContent.includes('n/a: no lipsync generations recorded'), 'cost shows n/a with a reason, never an invented figure');
  const nums = view().querySelectorAll('input[type=number]'); set(nums[0], '90'); set(nums[1], '10');
  click(btn('Save baseline', view()));
  ok(await until(() => view().textContent.includes('80 minutes'), 8000, 'time saved'), 'time saved = approved (1) x (90 - 10) = 80 minutes');
  ok(view().textContent.includes('An assumption, not a measurement'), 'time saved is labelled an assumption');

  // 8. setup + connectors
  tab('setup');
  ok(await until(() => view().textContent.includes('Webhook connectors'), 8000, 'setup'), 'Setup tab renders');
  const inputs = () => view().querySelectorAll('form input[type=text], form input[type=password]');
  let i = inputs(); set(i[0], 'crm'); set(i[1], 'http://example.com/h'); submit(view().querySelector('form'));
  ok(await until(() => banner().textContent.includes('https'), 5000, 'https'), 'http connector URL is refused with a clear message');
  i = inputs(); set(i[1], 'https://example.com/h'); set(i[3], 's3cret'); submit(view().querySelector('form'));
  ok(await until(() => [...view().querySelectorAll('td')].some((t) => t.textContent === 'crm'), 8000, 'crm row'), 'connector added and listed');
  ok(!d.body.textContent.includes('s3cret'), 'secret is never displayed');
  click(btn('Send test', view()));
  ok(await until(() => banner().textContent.includes('Test sent'), 8000, 'test sent'), 'test delivery sent');
  ok(await until(() => view().textContent.includes('connector.test'), 8000, 'delivery log'), 'delivery shows in the log');

  // 9. video run created through the API, reviewed in the UI
  const fd = new FormData();
  fd.append('source_audio', new Blob(['RIFFfake']), 'read.wav'); fd.append('reference_video', new Blob(['fake']), 'ref.mp4');
  const vr = await fetch(BASE + '/hub/runs/video', { method: 'POST', headers: { 'X-API-Key': 'ui-key' }, body: fd });
  ok(vr.status === 202, 'video run accepted');
  tab('video');
  ok(await until(() => view().textContent.includes('New long-form video') && view().textContent.includes('awaiting approval'), 15000, 'video run'), 'Video tab lists the run at its gate');
  click(btn('Details', view()));
  ok(await until(() => view().textContent.includes('Brief alignment check') && view().textContent.includes('Segments (3)'), 8000, 'video detail'), 'video detail shows alignment, consistency and segments');
  tab('approvals');
  ok(await until(() => view().textContent.includes('Waiting for you') && btn('Load video for review', view()), 8000, 'load btn'), 'video approval offers the video for review');
  click(btn('Load video for review', view()));
  flog.push('--- CLICK load video'); const gotMissing = await until(() => view().textContent.includes('no longer on disk'), 8000, 'missing file');
  if (!gotMissing) console.log('  FETCHES: ' + flog.slice(-14).join(' | '));
  if (!gotMissing) console.log('  VIEW: ' + view().textContent.replace(/\s+/g, ' ').slice(0, 700));
  ok(gotMissing, 'missing output is reported honestly, not hidden');

  // 10. inbound sources: the secret is shown once, never again
  tab('setup');
  ok(await until(() => view().textContent.includes('Inbound sources'), 8000, 'inbound panel'), 'Setup tab has the inbound sources panel');
  const inForm = [...view().querySelectorAll('form')].find((f) => f.querySelector('input[placeholder="crm-leads"]'));
  set(inForm.querySelector('input[placeholder="crm-leads"]'), 'crm-leads'); submit(inForm);
  ok(await until(() => view().textContent.includes('shown once') && view().textContent.includes('X-Hub-Signature-256'), 8000, 'secret'), 'new inbound secret is shown once with signing instructions');
  tab('briefs'); tab('setup');
  ok(await until(() => view().textContent.includes('crm-leads') && !view().textContent.includes('shown once'), 8000, 'secret gone'), 'secret is not shown again after a reload');
  // 11. brief form offers web research, video form offers the script voice
  tab('briefs');
  ok(await until(() => view().textContent.includes('research the market on the web'), 5000, 'web box'), 'brief form offers autonomous web research');
  tab('video');
  ok(await until(() => view().textContent.includes('Read the approved brief script aloud'), 5000, 'voice option'), 'video form offers the script-voice option');

  ok(errors.length === 0, 'no JavaScript errors' + (errors.length ? ': ' + errors.join(' | ') : ''));
  console.log(`\n${pass} passed, ${fail} failed`);
  process.exit(fail ? 1 : 0);
})().catch((e) => { console.error('HARNESS ERROR', e); process.exit(2); });
