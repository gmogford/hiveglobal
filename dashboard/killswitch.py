"""The dashboard's only write: trip the kill switch."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path


def trip(runtime: Path, reason: str = "operator-dashboard") -> None:
    """Atomically replace killswitch.json. OSError propagates so the UI can report it."""
    tmp = runtime / ".killswitch.tmp"
    tmp.write_text(json.dumps({"armed": True, "tripped": True, "reason": reason,
                               "ts": int(time.time() * 1000)}))
    os.replace(tmp, runtime / "killswitch.json")
