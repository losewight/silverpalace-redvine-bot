from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from typing import Any, Dict, Optional

from PIL import Image

from state import RunState

SCRIPT_DIR = (
    os.path.dirname(os.path.abspath(sys.executable))
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)
DEFAULT_LOG_PATH = os.path.join(SCRIPT_DIR, "unattended_log.jsonl")
SCHEMA_VERSION = 5


def append_event_log(log_path: Optional[str], event: Dict[str, Any]) -> None:
    if not log_path:
        return
    rec = {"ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "v": SCHEMA_VERSION}
    rec.update(event)
    try:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def emit_json(obj: Dict[str, Any]) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def dump_anomaly(
    im: Image.Image,
    reason: str,
    state: RunState,
    extra: Optional[Dict[str, Any]] = None,
    log_path: Optional[str] = None,
) -> Dict[str, Any]:
    out_path = os.path.join(SCRIPT_DIR, "latest_anomaly.png")
    im.save(out_path)
    report: Dict[str, Any] = {
        "status": "paused",
        "reason": reason,
        "screenshot": out_path,
        "run_id": state.run_id,
        "difficulty": state.difficulty,
        "round": state.round,
        "clues": state.clues,
        "insiders": state.modifiers.insider_count,
        "insider_cap": state.modifiers.insider_cap,
    }
    if extra:
        report.update(extra)
    append_event_log(log_path, report)
    return report
