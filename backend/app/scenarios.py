"""Loader for the 40-scenario contact-center evaluation dataset (`data/tickets_40.jsonl`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

DATA_PATH = Path(__file__).resolve().parents[2] / "data" / "tickets_40.jsonl"


def load_scenario_dicts() -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    with DATA_PATH.open("r", encoding="utf-8") as fh:
        for line in fh:
            clean = line.strip()
            if clean:
                rows.append(json.loads(clean))
    return rows


SCENARIO_CASES: List[Dict[str, Any]] = load_scenario_dicts()
