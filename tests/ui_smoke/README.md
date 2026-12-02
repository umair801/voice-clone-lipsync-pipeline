# Console smoke test (optional)

Drives the real console (`frontend/console.html`) in jsdom against the real
FastAPI app. Paid services are faked, so it costs nothing and needs no keys.
It is not part of `pytest`.

```
npm install jsdom            # once, in this folder
python serve.py              # terminal 1: app on http://127.0.0.1:8765
node ui.js                   # terminal 2: prints PASS/FAIL per check
```

It checks key handling, the brief, forecast and video flows, the approval gate
(including "a comment is required to reject"), ROI figures, connectors, that
secrets are never displayed, and that hostile input is shown as text.
