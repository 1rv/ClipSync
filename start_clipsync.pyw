"""Background launcher for ClipSync (runs without a console window via pythonw.exe)."""

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

LOG_PATH = ROOT / "data" / "clipsync.log"


def _setup_stdio() -> None:
    if sys.stdout is None or sys.stderr is None:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        log_file = open(LOG_PATH, "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = log_file
        if sys.stderr is None:
            sys.stderr = log_file


if __name__ == "__main__":
    _setup_stdio()
    try:
        from clipsync.app import main

        main()
    except Exception:
        traceback.print_exc()
        raise
