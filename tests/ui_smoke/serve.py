"""Starts the real app on 127.0.0.1:8765 with FAKE paid services (no network, no spend)."""
import os, sys, tempfile
REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, REPO); os.chdir(REPO)
os.environ["PIPELINE_API_KEY"] = "ui-key"
from _pytest.monkeypatch import MonkeyPatch
from tests.hub_helpers import make_hub
import api.hub as hub_api
import uvicorn
mp = MonkeyPatch()
mp.setattr("hub.connectors.is_public_url", lambda u: True)
hub, hooks = make_hub(__import__("pathlib").Path(tempfile.mkdtemp()), mp)
from main import app
app.dependency_overrides[hub_api.get_services] = lambda: hub
uvicorn.run(app, host="127.0.0.1", port=8765, log_level="warning")
