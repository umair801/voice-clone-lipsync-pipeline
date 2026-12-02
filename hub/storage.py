"""Small atomic JSON file helpers shared by the hub stores."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any


def read_json(path: Path | None, default: Any) -> Any:
    """Return the parsed file, or `default` if it is missing. A corrupt file is moved aside, not deleted."""
    if path is None or not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        path.replace(path.with_name(path.stem + ".corrupt.json"))
        return default


def write_json_atomic(path: Path, obj: Any) -> None:
    """Write via a temp file and rename. The file is owner-only (0600) because connectors.json holds webhook secrets."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(obj, indent=2, default=str), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:  # some filesystems (and Windows) do not support POSIX modes
        pass
    os.replace(tmp, path)
